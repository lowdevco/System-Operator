"""Non-blocking Antigravity-blue pulsing inner-edge glow and live cursor overlay for Windows."""

from __future__ import annotations

import atexit
import ctypes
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

from PIL import Image, ImageDraw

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

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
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


# Keep a permanent module-level reference so live HWNDs never invoke a GC'd WNDPROC thunk
_OVERLAY_WNDPROC = WNDPROC(_overlay_wnd_proc)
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
    r, g, b, a = img.convert("RGBa").split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def _edge_gradient_color(dist_from_edge: int, thickness: int) -> tuple[int, int, int, int]:
    """Compute inward-fading Antigravity cyan-blue pixel color at dist pixels from border."""
    if dist_from_edge <= 1:
        return (56, 189, 248, 250)  # Bright sky-cyan inner rim
    if dist_from_edge <= 3:
        return (96, 165, 250, 210)
    t = min(1.0, max(0.0, (dist_from_edge - 3) / max(1.0, float(thickness - 4))))
    alpha = int(round(170 * ((1.0 - t) ** 1.9)))
    return (37, 99, 235, alpha)


def _render_glow_border_image(width: int, height: int) -> Image.Image:
    """Render a continuous inward-fading Antigravity-blue rounded border inside (width x height)."""
    w = max(40, int(width))
    h = max(40, int(height))
    thickness = min(EDGE_THICKNESS, w // 3, h // 3)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    outer_radius = min(10, max(2, min(w, h) // 20))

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


def _render_cursor_image(ripple_progress: float | None = None) -> Image.Image:
    """Render glowing Antigravity-blue pointer arrow + crisp expanding click ripple."""
    s = CURSOR_CANVAS_SIZE
    cx = CURSOR_TIP
    cy = CURSOR_TIP
    canvas = Image.new("RGBA", (s, s), (0, 0, 0, 0))

    if ripple_progress is not None and 0.0 <= ripple_progress <= 1.0:
        ring_img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        rdraw = ImageDraw.Draw(ring_img)
        radius = int(7 + 30 * ripple_progress)
        alpha = int(245 * (1.0 - ripple_progress))
        rdraw.ellipse(
            [cx - radius, cy - radius, cx + radius, cy + radius],
            outline=(56, 189, 248, alpha),
            width=4,
        )
        inner_r = max(3, radius - 7)
        rdraw.ellipse(
            [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
            outline=(191, 219, 254, int(alpha * 0.7)),
            width=2,
        )
        canvas = Image.alpha_composite(canvas, ring_img)

    fg = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    fdraw = ImageDraw.Draw(fg)
    halo_pts = [
        (cx - 2, cy - 2),
        (cx - 2, cy + 31),
        (cx + 7, cy + 23),
        (cx + 15, cy + 34),
        (cx + 21, cy + 31),
        (cx + 14, cy + 20),
        (cx + 25, cy + 20),
    ]
    arrow_pts = [
        (cx, cy),
        (cx, cy + 27),
        (cx + 7, cy + 20),
        (cx + 14, cy + 31),
        (cx + 19, cy + 29),
        (cx + 12, cy + 18),
        (cx + 22, cy + 18),
    ]
    fdraw.polygon(halo_pts, fill=(37, 99, 235, 165))
    fdraw.polygon(arrow_pts, fill=(56, 189, 248, 255), outline=(255, 255, 255, 255))
    return Image.alpha_composite(canvas, fg)


class _LayeredBitmapWindow:
    """Manages a click-through, non-activating Win32 layered window backed by a 32-bit DIB."""

    def __init__(self, class_name: str, hinst: wt.HINSTANCE) -> None:
        ex_style = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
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
        if not self._hbmp or not self._bits.value:
            return
        ctypes.memmove(self._bits.value, raw, expected)
        self.update_position_alpha(x, y, constant_alpha, ensure_topmost=True)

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
                user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
                self._visible = True
                # Apply exclusion affinity only after DWM has initialized the visible layered surface
                if not self._affinity_applied:
                    if user32.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE):
                        self._affinity_applied = True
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
            self._affinity_applied = False

    def _alloc_dib(self, w: int, h: int) -> None:
        if self._hbmp:
            gdi32.DeleteObject(self._hbmp)
            self._hbmp = None
        self._bits = ctypes.c_void_p()
        self._width = 0
        self._height = 0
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


class VisualOverlay:
    """Thread-safe controller for Antigravity-blue pulsing inner border glow + pointer cursor."""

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

    def _ensure_started(self) -> queue.Queue[tuple[str, Any]] | None:
        if not self.enabled:
            return None
        with self._lock:
            if self._started and self._thread is not None and self._thread.is_alive():
                return self._cmd_queue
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
        """Display pulsing Antigravity-blue rounded border glow around visible bounds [x, y, w, h]."""
        if not bounds or len(bounds) != 4:
            with self._lock:
                if self._started:
                    self._cmd_queue.put(("target", ([0, 0, 0, 0], None)))
            return
        cmd_queue = self._ensure_started()
        if cmd_queue is None:
            return
        cmd_queue.put(("target", ([int(v) for v in bounds], int(hwnd) if hwnd else None)))

    def move_cursor(self, x: int, y: int, pulse: bool = False) -> None:
        """Glide the agent cursor to (x, y) and optionally animate a click ripple."""
        cmd_queue = self._ensure_started()
        if cmd_queue is None:
            return
        cmd_queue.put(("cursor", (int(x), int(y), bool(pulse))))

    def hide(self) -> None:
        """Hide both glow border and agent cursor immediately."""
        with self._lock:
            if not self._started:
                return
            cmd_queue = self._cmd_queue
        cmd_queue.put(("hide", None))

    def shutdown(self) -> None:
        """Cleanly tear down overlay windows."""
        with self._lock:
            if not self._started:
                return
            thread = self._thread
            cmd_queue = self._cmd_queue
            stop_event = self._stop_event
            self._started = False
            self._thread = None
            _LIVE_OVERLAYS.discard(self)
        cmd_queue.put(("quit", None))
        stop_event.set()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

    def _run_loop(
        self,
        stop_event: threading.Event | None = None,
        cmd_queue: queue.Queue[tuple[str, Any]] | None = None,
    ) -> None:  # pragma: no cover - GUI render loop
        stop_ev = stop_event or self._stop_event
        cmd_q = cmd_queue or self._cmd_queue
        cls_name: str | None = None
        hinst: wt.HINSTANCE | None = None
        border_win: _LayeredBitmapWindow | None = None
        cursor_win: _LayeredBitmapWindow | None = None

        def _hide_all() -> None:
            if border_win is not None:
                border_win.hide()
            if cursor_win is not None:
                cursor_win.hide()

        def _destroy_all() -> None:
            if border_win is not None:
                border_win.destroy()
            if cursor_win is not None:
                cursor_win.destroy()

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

            base_cursor_raw = _premultiplied_bgra(_render_cursor_image(None))
            ripple_raws = [_premultiplied_bgra(_render_cursor_image(i / 8.0)) for i in range(9)]

            border_bounds: list[int] | None = None
            tracked_hwnd: int | None = None
            cursor_pos: tuple[int, int] | None = None
            active_until = 0.0
            ripple_idx: int | None = None
            showing_ripple = False
            glide_state: dict[str, Any] | None = None
            last_topmost_at = 0.0
            last_bounds_check_at = 0.0
            msg = MSG()

            def _reset_visual_state() -> None:
                nonlocal border_bounds, tracked_hwnd, cursor_pos, ripple_idx, showing_ripple, glide_state
                _hide_all()
                border_bounds = None
                tracked_hwnd = None
                cursor_pos = None
                ripple_idx = None
                showing_ripple = False
                glide_state = None

            def _apply_border_bounds(bounds: list[int]) -> None:
                nonlocal border_bounds
                bx, by, bw, bh = bounds
                if bw > 20 and bh > 20:
                    new_bounds = [int(bx), int(by), int(bw), int(bh)]
                    if new_bounds != border_bounds or not border_win._visible:
                        border_bounds = new_bounds
                        border_img = _render_glow_border_image(new_bounds[2], new_bounds[3])
                        border_win.set_image(border_img, new_bounds[0], new_bounds[1], constant_alpha=235)
                    else:
                        border_win.ensure_topmost()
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

            while not stop_ev.is_set():
                pending_target: tuple[list[int], int | None] | None = None
                pending_cursor: tuple[int, int, bool] | None = None

                while True:
                    try:
                        cmd, payload = cmd_q.get_nowait()
                    except queue.Empty:
                        break

                    if cmd == "quit":
                        return
                    if cmd == "hide":
                        active_until = 0.0
                        pending_target = None
                        pending_cursor = None
                        _reset_visual_state()
                    elif cmd == "target":
                        if isinstance(payload, tuple) and len(payload) == 2:
                            pending_target = (payload[0], payload[1])
                        else:
                            pending_target = (payload, None)
                        tb, th = pending_target
                        if (tb and len(tb) == 4 and tb[2] > 20 and tb[3] > 20) or th:
                            active_until = time.monotonic() + self._idle_timeout
                    elif cmd == "cursor":
                        active_until = time.monotonic() + self._idle_timeout
                        pending_cursor = payload

                if pending_target is not None:
                    tgt_bounds, tgt_hwnd = pending_target
                    tracked_hwnd = tgt_hwnd
                    last_bounds_check_at = time.monotonic()
                    if self._bounds_resolver is not None and tracked_hwnd:
                        live = _resolve_live_bounds(tracked_hwnd)
                        if live is None:
                            tgt_bounds = [0, 0, 0, 0]
                        else:
                            tgt_bounds = live
                    _apply_border_bounds(tgt_bounds)
                    if cursor_win._visible:
                        cursor_win.ensure_topmost()
                    last_topmost_at = time.monotonic()

                if pending_cursor is not None:
                    tx, ty, pulse = pending_cursor
                    if cursor_pos is None:
                        cursor_pos = (tx, ty)
                        glide_state = None
                        cursor_win.set_raw_image(
                            base_cursor_raw,
                            CURSOR_CANVAS_SIZE,
                            CURSOR_CANVAS_SIZE,
                            tx - CURSOR_TIP,
                            ty - CURSOR_TIP,
                            255,
                        )
                        showing_ripple = False
                        ripple_idx = 0 if pulse else None
                    else:
                        sx, sy = cursor_pos
                        if abs(tx - sx) > 2 or abs(ty - sy) > 2:
                            if showing_ripple or not cursor_win._visible:
                                cursor_win.set_raw_image(
                                    base_cursor_raw,
                                    CURSOR_CANVAS_SIZE,
                                    CURSOR_CANVAS_SIZE,
                                    sx - CURSOR_TIP,
                                    sy - CURSOR_TIP,
                                    255,
                                )
                                showing_ripple = False
                            glide_state = {
                                "sx": sx,
                                "sy": sy,
                                "tx": tx,
                                "ty": ty,
                                "step": 0,
                                "steps": 4,
                                "pulse": bool(pulse),
                            }
                            ripple_idx = None
                        else:
                            glide_state = None
                            cursor_pos = (tx, ty)
                            if not pulse:
                                ripple_idx = None
                                if showing_ripple or not cursor_win._visible:
                                    cursor_win.set_raw_image(
                                        base_cursor_raw,
                                        CURSOR_CANVAS_SIZE,
                                        CURSOR_CANVAS_SIZE,
                                        tx - CURSOR_TIP,
                                        ty - CURSOR_TIP,
                                        255,
                                    )
                                    showing_ripple = False
                                else:
                                    cursor_win.update_position_alpha(
                                        tx - CURSOR_TIP,
                                        ty - CURSOR_TIP,
                                        255,
                                        ensure_topmost=True,
                                    )
                            else:
                                cursor_win.set_raw_image(
                                    base_cursor_raw,
                                    CURSOR_CANVAS_SIZE,
                                    CURSOR_CANVAS_SIZE,
                                    tx - CURSOR_TIP,
                                    ty - CURSOR_TIP,
                                    255,
                                )
                                showing_ripple = False
                                ripple_idx = 0
                    last_topmost_at = time.monotonic()

                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if msg.message == WM_QUIT:
                        return
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))

                now = time.monotonic()
                if now < active_until:
                    if tracked_hwnd and self._bounds_resolver is not None and (now - last_bounds_check_at) >= 0.12:
                        last_bounds_check_at = now
                        live = _resolve_live_bounds(tracked_hwnd)
                        if live is None:
                            active_until = 0.0
                            _reset_visual_state()
                            stop_ev.wait(0.03)
                            continue
                        if live != border_bounds:
                            _apply_border_bounds(live)
                            if cursor_win._visible:
                                cursor_win.ensure_topmost()

                    reassert_z = (now - last_topmost_at) >= 0.25
                    if border_bounds is not None and border_win._visible:
                        pulse_val = int(155 + 95 * (0.5 + 0.5 * math.sin(now * 4.5)))
                        border_win.update_position_alpha(
                            border_bounds[0],
                            border_bounds[1],
                            pulse_val,
                            ensure_topmost=reassert_z,
                        )

                    if glide_state is not None:
                        glide_state["step"] += 1
                        step = glide_state["step"]
                        steps = glide_state["steps"]
                        frac = step / float(steps)
                        sx = glide_state["sx"]
                        sy = glide_state["sy"]
                        tx = glide_state["tx"]
                        ty = glide_state["ty"]
                        ix = int(round(sx + (tx - sx) * frac))
                        iy = int(round(sy + (ty - sy) * frac))
                        cursor_pos = (ix, iy)
                        cursor_win.update_position_alpha(
                            ix - CURSOR_TIP,
                            iy - CURSOR_TIP,
                            255,
                            ensure_topmost=(reassert_z or step >= steps),
                        )
                        if step >= steps:
                            cursor_pos = (tx, ty)
                            if glide_state["pulse"]:
                                ripple_idx = 0
                            glide_state = None
                    elif ripple_idx is not None and cursor_pos is not None:
                        if ripple_idx < len(ripple_raws):
                            cursor_win.set_raw_image(
                                ripple_raws[ripple_idx],
                                CURSOR_CANVAS_SIZE,
                                CURSOR_CANVAS_SIZE,
                                cursor_pos[0] - CURSOR_TIP,
                                cursor_pos[1] - CURSOR_TIP,
                                255,
                            )
                            showing_ripple = True
                            ripple_idx += 1
                        else:
                            cursor_win.set_raw_image(
                                base_cursor_raw,
                                CURSOR_CANVAS_SIZE,
                                CURSOR_CANVAS_SIZE,
                                cursor_pos[0] - CURSOR_TIP,
                                cursor_pos[1] - CURSOR_TIP,
                                255,
                            )
                            showing_ripple = False
                            ripple_idx = None
                    elif reassert_z and cursor_win._visible:
                        cursor_win.ensure_topmost()

                    if reassert_z:
                        last_topmost_at = now
                else:
                    if (
                        border_bounds is not None
                        or tracked_hwnd is not None
                        or cursor_pos is not None
                        or cursor_win._visible
                        or border_win._visible
                    ):
                        _reset_visual_state()

                stop_ev.wait(0.015 if glide_state is not None else 0.03)
        except Exception as exc:
            print(f"[system-operator-overlay] error: {exc}", file=sys.stderr)
        finally:
            _destroy_all()
            if cls_name is not None:
                user32.UnregisterClassW(cls_name, hinst)
