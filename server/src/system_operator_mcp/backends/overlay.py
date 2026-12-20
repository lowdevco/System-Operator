"""Non-blocking overlay for Windows: window glow, agent pointer, and a human control bar.

The control bar (Pause / Resume / Stop) and the Esc key give the person at the desk a way to halt
agent input at any time. Both only change local state; nothing is sent to the model unless an
action is refused because the human paused or stopped control.
"""

from __future__ import annotations

import atexit
import ctypes
from contextlib import contextmanager
import ctypes.wintypes as wt
import itertools
import math
import os
import queue
import sys
import threading
import time
import weakref
from collections.abc import Callable
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SW_HIDE = 0
HWND_TOPMOST = wt.HWND(-1)
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
SWP_NOZORDER = 0x0004

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011

PM_REMOVE = 0x0001
WM_QUIT = 0x0012

EDGE_THICKNESS = 18
CURSOR_CANVAS_SIZE = 104
CURSOR_TIP = 52  # tip centered so expanding ripple rings never clip
CURSOR_SUPERSAMPLE = 4
RIPPLE_FRAMES = 12
RIPPLE_SEC = 0.38
FADE_SEC = 0.25

WM_MOUSEACTIVATE = 0x0021
WM_SETCURSOR = 0x0020
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MA_NOACTIVATE = 3
IDC_HAND = 32649
WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
LLKHF_INJECTED = 0x10
VK_ESCAPE = 0x1B
MONITOR_DEFAULTTONEAREST = 2

BLUE = (56, 189, 248)
AMBER = (251, 191, 36)
RED = (248, 113, 113)

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
_HGDI_ERROR_VAL = ctypes.c_void_p(-1).value
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE = wt.HANDLE(-3)
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = wt.HANDLE(-4)


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", wt.LONG), ("cy", wt.LONG)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", wt.BYTE),
        ("BlendFlags", wt.BYTE),
        ("SourceConstantAlpha", wt.BYTE),
        ("AlphaFormat", wt.BYTE),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wt.DWORD)]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wt.HWND),
        ("message", wt.UINT),
        ("wParam", wt.WPARAM),
        ("lParam", wt.LPARAM),
        ("time", wt.DWORD),
        ("pt", POINT),
    ]


# Strict 64-bit Win32 prototypes (missing restype/argtypes truncates handles to 32-bit c_int)
kernel32.GetModuleHandleW.argtypes = (wt.LPCWSTR,)
kernel32.GetModuleHandleW.restype = wt.HMODULE

user32.RegisterClassExW.argtypes = (ctypes.POINTER(WNDCLASSEXW),)
user32.RegisterClassExW.restype = wt.ATOM
user32.UnregisterClassW.argtypes = (wt.LPCWSTR, wt.HINSTANCE)
user32.UnregisterClassW.restype = wt.BOOL
_SET_THREAD_DPI_CONTEXT = getattr(user32, "SetThreadDpiAwarenessContext", None)
if _SET_THREAD_DPI_CONTEXT is not None:
    _SET_THREAD_DPI_CONTEXT.argtypes = (wt.HANDLE,)
    _SET_THREAD_DPI_CONTEXT.restype = wt.HANDLE
user32.CreateWindowExW.argtypes = (
    wt.DWORD,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.HWND,
    wt.HMENU,
    wt.HINSTANCE,
    wt.LPVOID,
)
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = (wt.HWND,)
user32.DestroyWindow.restype = wt.BOOL
user32.SetWindowPos.argtypes = (
    wt.HWND,
    wt.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.UINT,
)
user32.SetWindowPos.restype = wt.BOOL
user32.GetDC.argtypes = (wt.HWND,)
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = (wt.HWND, wt.HDC)
user32.ReleaseDC.restype = ctypes.c_int
user32.PeekMessageW.argtypes = (ctypes.POINTER(MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = (ctypes.POINTER(MSG),)
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = (ctypes.POINTER(MSG),)
user32.DispatchMessageW.restype = LRESULT
user32.DefWindowProcW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.DefWindowProcW.restype = LRESULT
user32.UpdateLayeredWindow.argtypes = (
    wt.HWND,
    wt.HDC,
    ctypes.POINTER(POINT),
    ctypes.POINTER(SIZE),
    wt.HDC,
    ctypes.POINTER(POINT),
    wt.COLORREF,
    ctypes.POINTER(BLENDFUNCTION),
    wt.DWORD,
)
user32.UpdateLayeredWindow.restype = wt.BOOL
user32.SetWindowDisplayAffinity.argtypes = (wt.HWND, wt.DWORD)
user32.SetWindowDisplayAffinity.restype = wt.BOOL
user32.SetWindowsHookExW.argtypes = (ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD)
user32.SetWindowsHookExW.restype = wt.HANDLE
user32.CallNextHookEx.argtypes = (wt.HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM)
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = (wt.HANDLE,)
user32.UnhookWindowsHookEx.restype = wt.BOOL
user32.MsgWaitForMultipleObjects.argtypes = (wt.DWORD, ctypes.c_void_p, wt.BOOL, wt.DWORD, wt.DWORD)
user32.MsgWaitForMultipleObjects.restype = wt.DWORD
user32.SetCapture.argtypes = (wt.HWND,)
user32.SetCapture.restype = wt.HWND
user32.ReleaseCapture.argtypes = ()
user32.ReleaseCapture.restype = wt.BOOL
user32.MonitorFromPoint.argtypes = (POINT, wt.DWORD)
user32.MonitorFromPoint.restype = wt.HANDLE
user32.GetMonitorInfoW.argtypes = (wt.HANDLE, ctypes.POINTER(MONITORINFO))
user32.GetMonitorInfoW.restype = wt.BOOL
user32.GetCursorPos.argtypes = (ctypes.POINTER(POINT),)
user32.GetCursorPos.restype = wt.BOOL
user32.LoadCursorW.argtypes = (wt.HINSTANCE, ctypes.c_void_p)
user32.LoadCursorW.restype = wt.HANDLE
user32.SetCursor.argtypes = (wt.HANDLE,)
user32.SetCursor.restype = wt.HANDLE
user32.GetWindowTextW.argtypes = (wt.HWND, wt.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
try:
    _shcore = ctypes.WinDLL("shcore")
    _shcore.GetDpiForMonitor.argtypes = (wt.HANDLE, ctypes.c_int, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.UINT))
    _shcore.GetDpiForMonitor.restype = ctypes.c_long
except OSError:  # pragma: no cover - pre-8.1 Windows
    _shcore = None

gdi32.CreateCompatibleDC.argtypes = (wt.HDC,)
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.DeleteDC.argtypes = (wt.HDC,)
gdi32.DeleteDC.restype = wt.BOOL
gdi32.SelectObject.argtypes = (wt.HDC, wt.HGDIOBJ)
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = (wt.HGDIOBJ,)
gdi32.DeleteObject.restype = wt.BOOL
gdi32.CreateDIBSection.argtypes = (
    wt.HDC,
    ctypes.POINTER(BITMAPINFOHEADER),
    wt.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wt.HANDLE,
    wt.DWORD,
)
gdi32.CreateDIBSection.restype = wt.HBITMAP

_CLASS_SEQ = itertools.count(1)


def _overlay_wnd_proc(hwnd: wt.HWND, msg: wt.UINT, wparam: wt.WPARAM, lparam: wt.LPARAM) -> int:
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


# Per-HWND message handlers for interactive overlay windows (the control bar).
_WINDOW_HANDLERS: dict[int, Callable[[int, int, int], int | None]] = {}


def _bar_wnd_proc(hwnd: wt.HWND, msg: wt.UINT, wparam: wt.WPARAM, lparam: wt.LPARAM) -> int:
    handler = _WINDOW_HANDLERS.get(int(hwnd or 0))
    if handler is not None:
        try:
            res = handler(int(msg), int(wparam or 0), int(lparam or 0))
        except Exception:
            res = None
        if res is not None:
            return res
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)


# Keep a permanent module-level reference so live HWNDs never invoke a GC'd WNDPROC thunk
_OVERLAY_WNDPROC = WNDPROC(_overlay_wnd_proc)
_BAR_WNDPROC = WNDPROC(_bar_wnd_proc)
_LIVE_OVERLAYS: weakref.WeakSet[VisualOverlay] = weakref.WeakSet()


def _shutdown_live_overlays() -> None:
    for ov in list(_LIVE_OVERLAYS):
        ov.shutdown()


atexit.register(_shutdown_live_overlays)


def _enable_thread_dpi_awareness() -> None:
    """Ensure the overlay render thread uses Per-Monitor DPI awareness so coordinates match UIA/DWM."""
    if _SET_THREAD_DPI_CONTEXT is None:
        return
    for ctx in (DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE):
        try:
            if _SET_THREAD_DPI_CONTEXT(ctx):
                return
        except Exception:
            continue


def _premultiplied_bgra(img: Image.Image) -> bytes:
    """Convert PIL RGBA image into Win32 premultiplied BGRA bytes."""
    return img.convert("RGBa").tobytes("raw", "BGRa")


def _edge_gradient_color(dist_from_edge: int, thickness: int) -> tuple[int, int, int, int]:
    """Compute inward-fading Antigravity cyan-blue pixel color at dist pixels from border."""
    if dist_from_edge <= 1:
        return (56, 189, 248, 250)  # Bright sky-cyan inner rim
    if dist_from_edge <= 3:
        return (96, 165, 250, 210)
    t = min(1.0, max(0.0, (dist_from_edge - 3) / max(1.0, float(thickness - 4))))
    alpha = int(round(170 * ((1.0 - t) ** 1.9)))
    return (37, 99, 235, alpha)


def _render_glow_border_image(width: int, height: int, scale: float = 1.0) -> Image.Image:
    """Render a continuous inward-fading Antigravity-blue rounded border inside (width x height)."""
    w = max(40, int(width))
    h = max(40, int(height))
    thickness = min(round(EDGE_THICKNESS * scale), w // 3, h // 3)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    outer_radius = min(round(10 * scale), max(2, min(w, h) // 20))

    # Draw from inside out so brighter outer rim strokes stay crisp on top with zero corner gaps
    for d in range(max(1, thickness) - 1, -1, -1):
        color = _edge_gradient_color(d, max(2, thickness))
        if color[3] <= 0:
            continue
        rad = max(0, outer_radius - d)
        stroke_w = 1 if d == 0 or d >= thickness - 1 else 2
        if rad > 0:
            draw.rounded_rectangle([d, d, w - 1 - d, h - 1 - d], radius=rad, outline=color, width=stroke_w)
        else:
            draw.rectangle([d, d, w - 1 - d, h - 1 - d], outline=color, width=stroke_w)
    return img


def _ease_in_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def _render_cursor_image(ripple_progress: float | None = None) -> Image.Image:
    """Render the agent pointer (anti-aliased arrow, white rim, soft shadow) plus an optional click ripple."""
    ss = CURSOR_SUPERSAMPLE
    s = CURSOR_CANVAS_SIZE * ss
    cx = cy = CURSOR_TIP * ss
    canvas = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    if ripple_progress is not None and 0.0 <= ripple_progress <= 1.0:
        e = _ease_out_cubic(ripple_progress)
        ring = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        rdraw = ImageDraw.Draw(ring, "RGBA")
        radius = int((6 + 32 * e) * ss)
        alpha = int(235 * (1.0 - ripple_progress) ** 1.4)
        rdraw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], fill=(*BLUE, alpha // 5))
        rdraw.ellipse([cx - radius, cy - radius, cx + radius, cy + radius], outline=(*BLUE, alpha), width=3 * ss)
        canvas = Image.alpha_composite(canvas, ring)

    # Classic pointer silhouette (tip at origin), scaled up for supersampling.
    arrow = [(0, 0), (0, 25), (6, 19.5), (10, 28.6), (14, 27), (10.2, 18.2), (17.8, 18.2)]
    g = 1.12 * ss
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).polygon([(cx + x * g, cy + y * g) for x, y in arrow], fill=255)
    rim = mask.filter(ImageFilter.MaxFilter(2 * int(1.6 * ss) + 1))  # white outline grows outward

    shadow_mask = rim.transform(rim.size, Image.Transform.AFFINE, (1, 0, -1.5 * ss, 0, 1, -2.5 * ss))
    shadow = Image.new("RGBA", (s, s), (2, 6, 23, 0))
    shadow.putalpha(shadow_mask.point(lambda v: v * 115 // 255).filter(ImageFilter.GaussianBlur(2.4 * ss)))
    canvas = Image.alpha_composite(canvas, shadow)

    white = Image.new("RGBA", (s, s), (255, 255, 255, 0))
    white.putalpha(rim)
    canvas = Image.alpha_composite(canvas, white)

    # Fill: vertical gradient from sky blue at the tip to deep blue at the tail.
    grad = Image.linear_gradient("L").resize((s, s))
    shifted = grad.transform((s, s), Image.Transform.AFFINE, (1, 0, 0, 0, s / (30 * g), -cy * s / (30 * g)))
    fill = Image.composite(Image.new("RGBA", (s, s), (29, 78, 216, 255)), Image.new("RGBA", (s, s), (*BLUE, 255)), shifted)
    fill.putalpha(mask)
    canvas = Image.alpha_composite(canvas, fill)

    return canvas.resize((CURSOR_CANVAS_SIZE, CURSOR_CANVAS_SIZE), Image.Resampling.LANCZOS)


_FONT_CACHE: dict[tuple[str, int], Any] = {}


def _font(size: int, bold: bool = False) -> Any:
    key = ("b" if bold else "r", size)
    if key not in _FONT_CACHE:
        names = ("seguisb.ttf", "segoeui.ttf") if bold else ("segoeui.ttf",)
        font = None
        for name in names:
            try:
                font = ImageFont.truetype(name, size)
                break
            except OSError:
                continue
        if font is None:
            try:
                font = ImageFont.load_default(size)
            except TypeError:  # Pillow < 10.1
                font = ImageFont.load_default()
        _FONT_CACHE[key] = font
    return _FONT_CACHE[key]


BAR_BUTTONS = {
    "running": ("pause", "stop"),
    "paused": ("resume", "stop"),
    "stopped": ("resume",),
}


def _render_bar(
    state: str,
    label: str,
    hover: str | None = None,
    pulse: float = 0.0,
    scale: float = 1.0,
) -> tuple[Image.Image, dict[str, tuple[int, int, int, int]]]:
    """Render the control bar pill; return (image, {button: (x0, y0, x1, y1)}) in output pixels."""
    ss = 2
    k = max(0.75, scale) * ss
    h = int(40 * k)
    pad = int(14 * k)
    btn = int(28 * k)
    gap = int(6 * k)
    title_font = _font(int(13 * k), bold=True)
    hint_font = _font(int(11 * k))
    color = {"running": BLUE, "paused": AMBER, "stopped": RED}.get(state, BLUE)
    title = {"running": f"Operating {label}" if label else "Operating", "paused": "Paused", "stopped": "Stopped"}[state]
    hint = {"running": "Esc to stop", "paused": "Agent is waiting", "stopped": "Agent input blocked"}[state]
    buttons = BAR_BUTTONS[state]

    probe = ImageDraw.Draw(Image.new("RGBA", (1, 1)))
    title_w = int(probe.textlength(title, font=title_font))
    hint_w = int(probe.textlength(hint, font=hint_font))
    dot_d = int(9 * k)
    text_x = pad + dot_d + int(10 * k)
    text_w = title_w + int(8 * k) + hint_w
    w = text_x + text_w + int(14 * k) + len(buttons) * (btn + gap) + pad - gap
    margin = int(10 * k)  # room for the drop shadow
    W, H = w + 2 * margin, h + 2 * margin
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))

    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        [margin, margin + int(3 * k), margin + w, margin + h + int(3 * k)], radius=h // 2, fill=(0, 0, 0, 110)
    )
    img = Image.alpha_composite(img, shadow.filter(ImageFilter.GaussianBlur(6 * k / 2)))

    # ImageDraw replaces RGBA pixels instead of blending, so each translucent layer is composited.
    def _layer(paint: Callable[[ImageDraw.ImageDraw], None]) -> None:
        nonlocal img
        layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        paint(ImageDraw.Draw(layer))
        img = Image.alpha_composite(img, layer)

    _layer(lambda ld: ld.rounded_rectangle([margin, margin, margin + w, margin + h], radius=h // 2, fill=(17, 19, 26, 238)))
    _layer(
        lambda ld: ld.rounded_rectangle(
            [margin, margin, margin + w, margin + h], radius=h // 2, outline=(255, 255, 255, 34), width=max(1, int(k))
        )
    )

    # Status dot with a soft halo.
    dcx, dcy = margin + pad + dot_d // 2, margin + h // 2
    halo = int(dot_d * (0.9 + 0.5 * pulse))
    _layer(lambda ld: ld.ellipse([dcx - halo, dcy - halo, dcx + halo, dcy + halo], fill=(*color, int(60 * (1 - pulse) + 20))))
    d = ImageDraw.Draw(img)
    d.ellipse([dcx - dot_d // 2, dcy - dot_d // 2, dcx + dot_d // 2, dcy + dot_d // 2], fill=(*color, 255))

    ty = margin + h // 2
    d.text((margin + text_x, ty), title, font=title_font, fill=(241, 245, 249, 255), anchor="lm")
    d.text((margin + text_x + title_w + int(8 * k), ty), hint, font=hint_font, fill=(148, 163, 184, 255), anchor="lm")

    rects: dict[str, tuple[int, int, int, int]] = {}
    bx = margin + text_x + text_w + int(14 * k)
    by = margin + (h - btn) // 2
    for name in buttons:
        hovered = hover == name
        if name == "stop":
            bg = (239, 68, 68, 200) if hovered else (255, 255, 255, 22)
        else:
            bg = (255, 255, 255, 52) if hovered else (255, 255, 255, 22)
        _layer(lambda ld, x=bx, c=bg: ld.rounded_rectangle([x, by, x + btn, by + btn], radius=btn // 2, fill=c))
        d = ImageDraw.Draw(img)
        icx, icy, u = bx + btn / 2, by + btn / 2, btn / 28.0
        ink = (241, 245, 249, 255)
        if name == "pause":
            for off in (-3.2, 3.2):
                d.rounded_rectangle(
                    [icx + (off - 1.6) * u, icy - 6 * u, icx + (off + 1.6) * u, icy + 6 * u], radius=int(1.2 * u), fill=ink
                )
        elif name == "resume":
            d.polygon([(icx - 4 * u, icy - 6.5 * u), (icx - 4 * u, icy + 6.5 * u), (icx + 6.5 * u, icy)], fill=ink)
        else:
            d.rounded_rectangle([icx - 5 * u, icy - 5 * u, icx + 5 * u, icy + 5 * u], radius=int(1.8 * u), fill=ink)
        rects[name] = tuple(int(v / ss) for v in (bx, by, bx + btn, by + btn))  # type: ignore[assignment]
        bx += btn + gap

    out = img.resize((W // ss, H // ss), Image.Resampling.LANCZOS)
    return out, rects


class _LayeredBitmapWindow:
    """Manages a click-through, non-activating Win32 layered window backed by a 32-bit DIB."""

    def __init__(self, class_name: str, hinst: wt.HINSTANCE, clickable: bool = False) -> None:
        ex_style = WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        if not clickable:
            ex_style |= WS_EX_TRANSPARENT
        self.hwnd: wt.HWND | None = user32.CreateWindowExW(
            ex_style,
            class_name,
            "",
            WS_POPUP,
            0,
            0,
            10,
            10,
            None,
            None,
            hinst,
            None,
        )
        self._mem_dc: wt.HDC | None = gdi32.CreateCompatibleDC(None) if self.hwnd else None
        self._hbmp: wt.HBITMAP | None = None
        self._bits = ctypes.c_void_p()
        self._width = 0
        self._height = 0
        self._visible = False
        self._affinity_applied = False

    def set_raw_image(self, raw: bytes, w: int, h: int, x: int, y: int, constant_alpha: int = 255) -> None:
        if not self.hwnd or not self._mem_dc or w <= 0 or h <= 0:
            return
        expected = int(w) * int(h) * 4
        if len(raw) != expected:
            raise ValueError(f"Expected {expected} BGRA bytes for {w}x{h} bitmap, got {len(raw)}.")
        if w != self._width or h != self._height or self._hbmp is None:
            self._alloc_dib(w, h)
        if not self._hbmp or not self._bits.value or (w, h) != (self._width, self._height):
            return
        ctypes.memmove(self._bits.value, raw, expected)
        self.update_position_alpha(x, y, constant_alpha)

    def set_image(self, img: Image.Image, x: int, y: int, constant_alpha: int = 255) -> None:
        self.set_raw_image(_premultiplied_bgra(img), img.size[0], img.size[1], x, y, constant_alpha)

    def update_position_alpha(
        self,
        x: int,
        y: int,
        constant_alpha: int,
        ensure_topmost: bool = False,
    ) -> None:
        if not self.hwnd or not self._mem_dc or not self._hbmp:
            return
        old_bmp = gdi32.SelectObject(self._mem_dc, self._hbmp)
        if not old_bmp or old_bmp == _HGDI_ERROR_VAL:
            return
        try:
            pt_dst = POINT(int(x), int(y))
            sz = SIZE(self._width, self._height)
            pt_src = POINT(0, 0)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, max(0, min(255, int(constant_alpha))), AC_SRC_ALPHA)
            ok = user32.UpdateLayeredWindow(
                self.hwnd,
                None,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
            if ok and (not self._visible or ensure_topmost):
                flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
                if not self._visible:
                    flags |= SWP_SHOWWINDOW
                if not self._affinity_applied:
                    self._affinity_applied = bool(user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE))
                if not user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags):
                    return
                self._visible = True
                if not self._affinity_applied:
                    self._affinity_applied = bool(user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE))
                    if not self._affinity_applied:
                        print(f"[system-operator-overlay] capture exclusion failed: {ctypes.get_last_error()}", file=sys.stderr)
        finally:
            gdi32.SelectObject(self._mem_dc, old_bmp)

    def ensure_topmost(self) -> None:
        if self.hwnd and self._visible:
            user32.SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE,
            )

    def hide(self) -> None:
        if self.hwnd and self._visible:
            user32.SetWindowPos(
                self.hwnd,
                HWND_TOPMOST,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_NOZORDER | SWP_HIDEWINDOW,
            )
            self._visible = False

    def _alloc_dib(self, w: int, h: int) -> None:
        if not self._mem_dc:
            return
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = w
        bmi.biHeight = -h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(
            self._mem_dc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits),
            None,
            0,
        )
        if hbmp and bits.value:
            if self._hbmp:
                gdi32.DeleteObject(self._hbmp)
            self._hbmp = hbmp
            self._bits = bits
            self._width = w
            self._height = h
        elif hbmp:
            gdi32.DeleteObject(hbmp)

    def destroy(self) -> None:
        self.hide()
        if self._hbmp:
            gdi32.DeleteObject(self._hbmp)
            self._hbmp = None
        self._bits = ctypes.c_void_p()
        if self._mem_dc:
            gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
            self.hwnd = None


@contextmanager
def clean_screen_crop():
    """Hide non-excluded surfaces on their owning thread during the screen fallback."""
    resume = threading.Event()
    try:
        for overlay in list(_LIVE_OVERLAYS):
            if not overlay._capture_safe and overlay._thread and overlay._thread.is_alive():
                hidden = threading.Event()
                overlay._cmd_queue.put(("suspend", (hidden, resume)))
                overlay._wake.set()
                if not hidden.wait(0.5):
                    raise TimeoutError("Could not exclude overlay from capture")
        yield
    finally:
        resume.set()


class VisualOverlay:
    """Thread-safe controller for Antigravity-blue inner border glow + pointer cursor."""

    def __init__(
        self,
        enabled: bool | None = None,
        idle_timeout_sec: float = 6.0,
        bounds_resolver: Callable[[int], list[int] | None] | None = None,
    ) -> None:
        if enabled is None:
            enabled = os.environ.get("SYSTEM_OPERATOR_OVERLAY", "1").strip() != "0"
        self.enabled = enabled
        self._idle_timeout = max(0.5, idle_timeout_sec)
        self._bounds_resolver = bounds_resolver
        self._cmd_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._started = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Human control latch: "running" | "paused" | "stopped". Only the person at the desk changes
        # it (bar buttons, physical Esc); the agent can read it but never clear it.
        self._control = "running"
        self.bar_enabled = os.environ.get("SYSTEM_OPERATOR_CONTROL_BAR", "1").strip() != "0"
        self.esc_enabled = os.environ.get("SYSTEM_OPERATOR_ESC_STOP", "1").strip() != "0"
        self._bar_rect: tuple[int, int, int, int] | None = None  # screen rect, read from caller threads
        self._bar_hwnd: int | None = None
        self._wake = threading.Event()
        self._hook_active = threading.Event()
        self._capture_safe = True

    def control_state(self) -> str:
        return self._control if self.enabled else "running"

    def set_control(self, state: str) -> None:
        """Set the human control latch (bar buttons / Esc). Not exposed to the agent."""
        if state not in ("running", "paused", "stopped"):
            raise ValueError(state)
        if not self.enabled:
            return
        self._control = state
        self._wake.set()
        if state != "running":
            self._ensure_started()

    def clear_bar_for_point(self, x: int, y: int) -> None:
        """Ask the owner thread to relocate the bar before foreground hit-testing."""
        rect = self._bar_rect
        if rect and rect[0] <= x < rect[2] and rect[1] <= y < rect[3]:
            ack = threading.Event()
            self._cmd_queue.put(("avoid", (x, y, ack)))
            self._wake.set()
            moved = ack.wait(0.5)
            rect = self._bar_rect
            if not moved or (rect and rect[0] <= x < rect[2] and rect[1] <= y < rect[3]):
                from ..safety import SafetyViolation
                raise SafetyViolation("input_failed", "Control bar still covers the target. No input sent.")

    def _pump_escape(self, stop: threading.Event, hinst: Any) -> None:
        # Low-level callbacks run on the installing thread. Keep PIL and UIA off it.
        def keyboard(code: int, key: int, data: int) -> int:
            if code >= 0 and key in (WM_KEYDOWN, WM_SYSKEYDOWN) and self._hook_active.is_set():
                kb = ctypes.cast(data, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if kb.vkCode == VK_ESCAPE and not kb.flags & LLKHF_INJECTED:
                    self._control = "stopped"
                    self._wake.set()
            return user32.CallNextHookEx(None, code, key, data)

        callback = HOOKPROC(keyboard)
        msg = MSG()
        while not stop.is_set():
            if not self._hook_active.wait(0.1) or stop.is_set():
                continue
            handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, callback, hinst, 0)
            if not handle:
                print(f"[system-operator-overlay] Esc hook failed: {ctypes.get_last_error()}", file=sys.stderr)
                stop.wait(1)
                continue
            try:
                while self._hook_active.is_set() and not stop.is_set():
                    # Wake immediately for input, with a bounded shutdown timeout.
                    user32.MsgWaitForMultipleObjects(0, None, False, 100, 0x04FF)
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                user32.UnhookWindowsHookEx(handle)

    def _ensure_started(self) -> queue.Queue[tuple[str, Any]] | None:
        if not self.enabled:
            return None
        with self._lock:
            if self._started and self._thread is not None and self._thread.is_alive():
                return None if self._stop_event.is_set() else self._cmd_queue
            stop_event = threading.Event()
            cmd_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
            thread = threading.Thread(
                target=self._run_loop,
                args=(stop_event, cmd_queue),
                name="system-operator-overlay",
                daemon=True,
            )
            self._stop_event = stop_event
            self._cmd_queue = cmd_queue
            self._started = True
            self._thread = thread
            _LIVE_OVERLAYS.add(self)
            try:
                thread.start()
            except Exception:
                self._started = False
                self._thread = None
                _LIVE_OVERLAYS.discard(self)
                return None
            return cmd_queue

    def show_target(self, bounds: list[int] | None, hwnd: int | None = None) -> None:
        """Display Antigravity-blue rounded border glow around visible bounds [x, y, w, h]."""
        if not bounds or len(bounds) != 4:
            with self._lock:
                if self._started:
                    self._cmd_queue.put(("target", ([0, 0, 0, 0], None)))
                    self._wake.set()
            return
        cmd_queue = self._ensure_started()
        if cmd_queue is None:
            return
        cmd_queue.put(("target", ([int(v) for v in bounds], int(hwnd) if hwnd else None)))
        self._wake.set()

    def move_cursor(self, x: int, y: int, pulse: bool = False) -> None:
        """Glide the agent cursor to (x, y) and optionally animate a click ripple."""
        cmd_queue = self._ensure_started()
        if cmd_queue is None:
            return
        cmd_queue.put(("cursor", (int(x), int(y), bool(pulse))))
        self._wake.set()

    def hide(self) -> None:
        """Hide both glow border and agent cursor immediately."""
        with self._lock:
            if not self._started:
                return
            cmd_queue = self._cmd_queue
        cmd_queue.put(("hide", None))
        self._wake.set()

    def shutdown(self) -> None:
        """Cleanly tear down overlay windows."""
        with self._lock:
            if not self._started:
                return
            thread = self._thread
            stop_event = self._stop_event
            stop_event.set()
            self._wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._started = False
                self._thread = None
                _LIVE_OVERLAYS.discard(self)

    def _run_loop(
        self,
        stop_event: threading.Event | None = None,
        cmd_queue: queue.Queue[tuple[str, Any]] | None = None,
    ) -> None:  # pragma: no cover - GUI render loop
        stop_ev = stop_event or self._stop_event
        cmd_q = cmd_queue or self._cmd_queue
        cls_name: str | None = None
        bar_cls_name: str | None = None
        hinst: wt.HINSTANCE | None = None
        border_win: _LayeredBitmapWindow | None = None
        cursor_win: _LayeredBitmapWindow | None = None
        bar_win: _LayeredBitmapWindow | None = None
        hook_thread = None

        def _hide_all() -> None:
            for w in (border_win, cursor_win):
                if w is not None:
                    w.hide()

        def _destroy_all() -> None:
            for w in (border_win, cursor_win, bar_win):
                if w is not None:
                    w.destroy()

        try:
            _enable_thread_dpi_awareness()
            cls_name = f"SystemOperatorOverlay_{os.getpid()}_{next(_CLASS_SEQ)}"
            hinst = kernel32.GetModuleHandleW(None)

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = _OVERLAY_WNDPROC
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                err = ctypes.get_last_error()
                print(f"[system-operator-overlay] RegisterClassExW failed: {err}", file=sys.stderr)
                cls_name = None
                return

            border_win = _LayeredBitmapWindow(cls_name, hinst)
            cursor_win = _LayeredBitmapWindow(cls_name, hinst)

            # The control bar is optional; any failure here leaves glow + pointer working.
            bar_state: dict[str, Any] = {"key": None, "rects": {}, "pos": None, "bottom": False, "hover": None}
            if self.bar_enabled:
                try:
                    bar_cls_name = f"SystemOperatorBar_{os.getpid()}_{next(_CLASS_SEQ)}"
                    bwc = WNDCLASSEXW()
                    bwc.cbSize = ctypes.sizeof(WNDCLASSEXW)
                    bwc.lpfnWndProc = _BAR_WNDPROC
                    bwc.hInstance = hinst
                    bwc.lpszClassName = bar_cls_name
                    if user32.RegisterClassExW(ctypes.byref(bwc)):
                        bar_win = _LayeredBitmapWindow(bar_cls_name, hinst, clickable=True)
                    else:
                        bar_cls_name = None
                except Exception as exc:
                    print(f"[system-operator-overlay] control bar unavailable: {exc}", file=sys.stderr)
                    bar_win = None

            def _bar_hit(x: int, y: int) -> str | None:
                for name, (x0, y0, x1, y1) in bar_state["rects"].items():
                    if x0 <= x <= x1 and y0 <= y <= y1:
                        return name
                return None

            def _bar_handler(msg_id: int, wparam: int, lparam: int) -> int | None:
                if msg_id == 0x0084 and self._bar_rect:  # WM_NCHITTEST: transparent shadow
                    px = ctypes.c_short(lparam).value
                    py = ctypes.c_short(lparam >> 16).value
                    left, top, right, bottom = self._bar_rect
                    margin = (bottom - top) // 6
                    if not (left + margin <= px < right - margin and top + margin <= py < bottom - margin):
                        return -1  # HTTRANSPARENT
                if msg_id == WM_MOUSEACTIVATE:
                    return MA_NOACTIVATE  # never steal focus from the user's window
                if msg_id == WM_SETCURSOR and bar_state["hover"]:
                    user32.SetCursor(user32.LoadCursorW(None, ctypes.c_void_p(IDC_HAND)))
                    return 1
                if msg_id == WM_LBUTTONDOWN:
                    bar_state["pressed"] = _bar_hit(ctypes.c_short(lparam).value, ctypes.c_short(lparam >> 16).value)
                    user32.SetCapture(self._bar_hwnd)
                    return 0
                if msg_id == WM_LBUTTONUP:
                    user32.ReleaseCapture()
                    x = ctypes.c_short(lparam & 0xFFFF).value
                    y = ctypes.c_short((lparam >> 16) & 0xFFFF).value
                    hit = _bar_hit(x, y)
                    pressed = bar_state.pop("pressed", None)
                    if not hit or hit != pressed:
                        return 0
                    if hit == "pause":
                        self._control = "paused"
                    elif hit == "resume":
                        self._control = "running"
                    elif hit == "stop":
                        self._control = "stopped"
                    bar_state["key"] = None  # force redraw
                    return 0
                return None

            if bar_win is not None and bar_win.hwnd:
                _WINDOW_HANDLERS[int(bar_win.hwnd)] = _bar_handler
                self._bar_hwnd = int(bar_win.hwnd)

            if self.esc_enabled:
                hook_thread = threading.Thread(target=self._pump_escape, args=(stop_ev, hinst),
                                               name="system-operator-esc", daemon=True)
                hook_thread.start()

            cursor_size = CURSOR_CANVAS_SIZE
            cursor_tip = CURSOR_TIP
            frames: dict[int | None, bytes] = {}

            def _frame(index: int | None) -> bytes:
                if index not in frames:
                    img = _render_cursor_image(None if index is None else index / (RIPPLE_FRAMES - 1))
                    if img.width != cursor_size:
                        img = img.resize((cursor_size, cursor_size), Image.Resampling.LANCZOS)
                    frames[index] = _premultiplied_bgra(img)
                return frames[index]

            border_bounds: list[int] | None = None
            border_scale = 1.0
            tracked_hwnd: int | None = None
            cursor_pos: tuple[int, int] | None = None
            active_until = 0.0
            ripple_t0: float | None = None
            ripple_shown: int | None = None
            glide_state: dict[str, Any] | None = None
            fade_t0: float | None = None
            last_bounds_check_at = 0.0
            msg = MSG()

            def _reset_visual_state() -> None:
                nonlocal border_bounds, tracked_hwnd, cursor_pos, ripple_t0, ripple_shown, glide_state, fade_t0
                _hide_all()
                border_bounds = None
                tracked_hwnd = None
                cursor_pos = None
                ripple_t0 = None
                ripple_shown = None
                glide_state = None
                fade_t0 = None

            def _show_base_cursor(x: int, y: int, alpha: int = 255) -> None:
                nonlocal ripple_shown
                cursor_win.set_raw_image(
                    _frame(None), cursor_size, cursor_size, x - cursor_tip, y - cursor_tip, alpha
                )
                ripple_shown = None

            def _apply_border_bounds(bounds: list[int], alpha: int = 235) -> None:
                nonlocal border_bounds, border_scale
                bx, by, bw, bh = bounds
                if bw > 20 and bh > 20:
                    new_bounds = [int(bx), int(by), int(bw), int(bh)]
                    if new_bounds != border_bounds or not border_win._visible:
                        scale = _work_area((bx + bw // 2, by + bh // 2))[-1]
                        if (border_bounds and new_bounds[2:] == border_bounds[2:] and border_win._visible
                                and scale == border_scale):
                            border_bounds = new_bounds
                            border_win.update_position_alpha(bx, by, alpha)
                            return
                        border_bounds = new_bounds
                        border_scale = scale
                        border_img = _render_glow_border_image(bw, bh, scale)
                        border_win.set_image(border_img, new_bounds[0], new_bounds[1], constant_alpha=alpha)
                else:
                    border_win.hide()
                    border_bounds = None

            def _resolve_live_bounds(hwnd: int) -> list[int] | None:
                if self._bounds_resolver is None:
                    return None
                try:
                    return self._bounds_resolver(hwnd)
                except Exception:
                    return None

            def _work_area(anchor: tuple[int, int]) -> tuple[int, int, int, int, float]:
                hmon = user32.MonitorFromPoint(POINT(int(anchor[0]), int(anchor[1])), MONITOR_DEFAULTTONEAREST)
                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                user32.GetMonitorInfoW(hmon, ctypes.byref(mi))
                scale = 1.0
                if _shcore is not None:
                    dx, dy = wt.UINT(96), wt.UINT(96)
                    if _shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx), ctypes.byref(dy)) == 0:
                        scale = dx.value / 96.0 if dx.value else 1.0
                w = mi.rcWork
                return w.left, w.top, w.right, w.bottom, scale

            def _update_bar(show: bool) -> None:
                if bar_win is None:
                    return
                if not show:
                    if bar_win._visible:
                        bar_win.hide()
                    self._bar_rect = None
                    bar_state["key"] = None
                    return
                anchor = (
                    (border_bounds[0] + border_bounds[2] // 2, border_bounds[1] + border_bounds[3] // 2)
                    if border_bounds
                    else (cursor_pos or bar_state.get("anchor", (0, 0)))
                )
                bar_state["anchor"] = anchor
                state = self._control
                # Poll hover promptly but avoid monitor and cross-process title reads per frame.
                layout = (anchor, tracked_hwnd, state)
                now = time.monotonic()
                if layout != bar_state.get("layout") or now >= bar_state.get("refresh", 0):
                    label = ""
                    if tracked_hwnd and state == "running":
                        buf = ctypes.create_unicode_buffer(64)
                        user32.GetWindowTextW(tracked_hwnd, buf, 64)
                        label = buf.value.strip()
                        if len(label) > 28:
                            label = label[:27].rstrip() + "…"
                    bar_state.update(layout=layout, area=_work_area(anchor), label=label, refresh=now + 0.5)
                left, top, right, bottom, scale = bar_state["area"]
                label = bar_state["label"]
                pt = POINT()
                hover = None
                pos = bar_state["pos"]
                if pos is not None and user32.GetCursorPos(ctypes.byref(pt)):
                    hover = _bar_hit(pt.x - pos[0], pt.y - pos[1])
                bar_state["hover"] = hover
                key = (state, label, hover, round(scale, 2), bar_state["bottom"], left, top, right, bottom)
                if key == bar_state["key"]:
                    return
                img, rects = _render_bar(state, label, hover=hover, pulse=0.65, scale=scale)
                if 0 < right - left < img.width:
                    ratio = (right - left) / img.width
                    img = img.resize((right - left, max(1, round(img.height * ratio))), Image.Resampling.LANCZOS)
                    rects = {k: tuple(round(v * ratio) for v in r) for k, r in rects.items()}
                x = left + (right - left - img.width) // 2
                y = bottom - img.height if bar_state["bottom"] else top
                point = bar_state.get("avoid")
                if point and x <= point[0] < x + img.width and y <= point[1] < y + img.height:
                    bar_state["bottom"] = not bar_state["bottom"]
                    key = None  # re-check layout after the flip
                    y = bottom - img.height if bar_state["bottom"] else top
                bar_win.set_image(img, x, y, 255)
                bar_state.update(key=key, rects=rects, pos=(x, y))
                self._bar_rect = (x, y, x + img.width, y + img.height)

            while not stop_ev.is_set():
                self._wake.clear()
                acknowledgments = []
                pending_target: tuple[list[int], int | None] | None = None
                pending_cursor: tuple[int, int, bool] | None = None

                while True:
                    try:
                        cmd, payload = cmd_q.get_nowait()
                    except queue.Empty:
                        break

                    if cmd == "quit":
                        return
                    if cmd == "suspend":
                        hidden, resume = payload
                        _hide_all()
                        _update_bar(False)
                        hidden.set()
                        resume.wait(timeout=2)
                        if time.monotonic() < active_until and self._control == "running":
                            if border_bounds:
                                _apply_border_bounds(border_bounds)
                            if cursor_pos:
                                _show_base_cursor(*cursor_pos)
                    elif cmd == "avoid":
                        bar_state.update(avoid=payload[:2], key=None)
                        acknowledgments.append(payload[2])
                    elif cmd == "hide":
                        bar_state.update(avoid=None, key=None)
                        _update_bar(False)
                        active_until = 0.0
                        pending_target = None
                        pending_cursor = None
                        _reset_visual_state()
                    elif cmd == "target":
                        if isinstance(payload, tuple) and len(payload) == 2:
                            pending_target = (payload[0], payload[1])
                        else:
                            pending_target = (payload, None)
                        tb, _ = pending_target
                        if tb and len(tb) == 4 and tb[2] > 20 and tb[3] > 20:
                            active_until = time.monotonic() + self._idle_timeout
                            if fade_t0 is not None and border_bounds:
                                border_win.update_position_alpha(*border_bounds[:2], 235)
                            fade_t0 = None
                    elif cmd == "cursor":
                        active_until = time.monotonic() + self._idle_timeout
                        if fade_t0 is not None and border_bounds:
                            border_win.update_position_alpha(*border_bounds[:2], 235)
                        fade_t0 = None
                        pending_cursor = payload

                if pending_target or pending_cursor:
                    self._capture_safe = False
                    if self.esc_enabled and self._control == "running" and active_until > time.monotonic():
                        self._hook_active.set()
                if pending_target is not None:
                    tgt_bounds, tgt_hwnd = pending_target
                    tracked_hwnd = tgt_hwnd
                    last_bounds_check_at = time.monotonic()
                    _apply_border_bounds(tgt_bounds)
                    if cursor_win._visible and not pending_cursor:
                        cursor_win.ensure_topmost()

                if pending_cursor is not None:
                    tx, ty, pulse = pending_cursor
                    bar_state["avoid"] = (tx, ty)
                    rect = self._bar_rect
                    if rect and rect[0] <= tx < rect[2] and rect[1] <= ty < rect[3]:
                        bar_state["key"] = None
                    size = 2 * round(CURSOR_TIP * _work_area((tx, ty))[-1])
                    if size != cursor_size:
                        cursor_size, cursor_tip = size, size // 2
                        frames.clear()
                        cursor_pos = None
                    now = time.monotonic()
                    if pulse or cursor_pos is None or not cursor_win._visible:
                        cursor_pos = (tx, ty)
                        glide_state = None
                        _show_base_cursor(tx, ty)
                        ripple_t0 = now if pulse else None
                    else:
                        sx, sy = cursor_pos
                        dist = math.hypot(tx - sx, ty - sy)
                        if dist > 2:
                            if ripple_shown is not None:
                                _show_base_cursor(sx, sy)
                            # Duration grows gently with distance so long jumps stay readable.
                            dur = min(0.12, 0.04 + dist / 12000.0)
                            glide_state = {"sx": sx, "sy": sy, "tx": tx, "ty": ty, "t0": now, "dur": dur, "pulse": bool(pulse)}
                            ripple_t0 = None
                        else:
                            glide_state = None
                            cursor_pos = (tx, ty)
                            if ripple_shown is not None or not pulse:
                                _show_base_cursor(tx, ty)
                            ripple_t0 = now if pulse else None

                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_QUIT:
                        return
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

                now = time.monotonic()
                control = self._control
                active = now < active_until
                if self.esc_enabled and ((active and control == "running") or control == "paused"):
                    self._hook_active.set()
                else:
                    self._hook_active.clear()
                try:
                    _update_bar(active or control != "running")
                except Exception as exc:
                    print(f"[system-operator-overlay] control bar disabled: {exc}", file=sys.stderr)
                    if bar_win is not None:
                        _WINDOW_HANDLERS.pop(self._bar_hwnd, None)
                        bar_win.destroy()
                    self._bar_hwnd = None
                    bar_win = None
                    self._bar_rect = None

                if bar_win and bar_win._visible and (pending_cursor or pending_target):
                    bar_win.ensure_topmost()
                self._capture_safe = all(
                    not w or not w._visible or getattr(w, "_affinity_applied", False)
                    for w in (border_win, cursor_win, bar_win)
                )
                for ack in acknowledgments:
                    ack.set()

                if control != "running":
                    # Human paused/stopped: drop the agent visuals, keep only the bar.
                    if border_bounds is not None or cursor_win._visible or border_win._visible:
                        _reset_visual_state()
                    self._wake.wait(0.05)
                    continue

                if active:
                    if tracked_hwnd and self._bounds_resolver is not None and (now - last_bounds_check_at) >= 0.12:
                        last_bounds_check_at = now
                        live = _resolve_live_bounds(tracked_hwnd)
                        if live is None:
                            _update_bar(False)
                            active_until = 0.0
                            _reset_visual_state()
                            self._wake.wait(0.03)
                            continue
                        if live != border_bounds:
                            _apply_border_bounds(live)
                            if cursor_win._visible:
                                cursor_win.ensure_topmost()
                            if bar_win and bar_win._visible:
                                bar_win.ensure_topmost()

                    # Keep the large border static. Only the small pointer animates.
                    if glide_state is not None:
                        frac = (now - glide_state["t0"]) / glide_state["dur"]
                        e = _ease_in_out_cubic(frac)
                        sx, sy, tx, ty = glide_state["sx"], glide_state["sy"], glide_state["tx"], glide_state["ty"]
                        ix = int(round(sx + (tx - sx) * e))
                        iy = int(round(sy + (ty - sy) * e))
                        cursor_pos = (ix, iy)
                        done = frac >= 1.0
                        cursor_win.update_position_alpha(
                            ix - cursor_tip, iy - cursor_tip, 255, ensure_topmost=False
                        )
                        if done:
                            cursor_pos = (tx, ty)
                            ripple_t0 = now if glide_state["pulse"] else None
                            glide_state = None
                    elif ripple_t0 is not None and cursor_pos is not None:
                        p = (now - ripple_t0) / RIPPLE_SEC
                        if p < 1.0:
                            idx = min(RIPPLE_FRAMES - 1, int(p * RIPPLE_FRAMES))
                            if idx != ripple_shown:
                                cursor_win.set_raw_image(
                                    _frame(idx),
                                    cursor_size,
                                    cursor_size,
                                    cursor_pos[0] - cursor_tip,
                                    cursor_pos[1] - cursor_tip,
                                    255,
                                )
                                ripple_shown = idx
                        else:
                            _show_base_cursor(cursor_pos[0], cursor_pos[1])
                            ripple_t0 = None
                elif border_win._visible or cursor_win._visible or border_bounds is not None or tracked_hwnd is not None:
                    # Idle: fade out instead of vanishing abruptly.
                    if fade_t0 is None:
                        if ripple_shown is not None and cursor_pos:
                            _show_base_cursor(*cursor_pos)
                        fade_t0 = now
                        glide_state = None
                        ripple_t0 = None
                    f = (now - fade_t0) / FADE_SEC
                    if f >= 1.0:
                        _reset_visual_state()
                    else:
                        alpha = int(255 * (1.0 - _ease_out_cubic(f)))
                        if border_bounds is not None and border_win._visible:
                            border_win.update_position_alpha(border_bounds[0], border_bounds[1], round(alpha * 235 / 255))
                        if cursor_pos is not None and cursor_win._visible:
                            cursor_win.update_position_alpha(cursor_pos[0] - cursor_tip, cursor_pos[1] - cursor_tip, alpha)
                    self._wake.wait(0.016)
                    continue

                self._wake.wait(0.016 if glide_state or ripple_t0 is not None else (0.04 if active else 1.0))
        except Exception as exc:
            print(f"[system-operator-overlay] error: {exc}", file=sys.stderr)
        finally:
            stop_ev.set()
            self._hook_active.clear()
            if hook_thread:
                hook_thread.join(timeout=0.5)
            if bar_win is not None and bar_win.hwnd:
                _WINDOW_HANDLERS.pop(int(bar_win.hwnd), None)
            self._bar_hwnd = None
            self._bar_rect = None
            _destroy_all()
            self._capture_safe = True
            if cls_name is not None:
                user32.UnregisterClassW(cls_name, hinst)
            if bar_cls_name is not None:
                user32.UnregisterClassW(bar_cls_name, hinst)
