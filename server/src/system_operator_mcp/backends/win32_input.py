"""Low-level Win32 window inspection, capture, elevation checks, and SendInput helpers."""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import io
import logging
import os
import time
from typing import Iterable

import psutil
import win32api
import win32con
import win32gui
import win32clipboard
import win32process
import win32ui
from PIL import Image, ImageChops, ImageGrab

from ..models import WindowInfo

logger = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    _SHCORE: ctypes.WinDLL | None = ctypes.WinDLL("shcore", use_last_error=True)
except Exception:
    _SHCORE = None
try:
    _SHELL32: ctypes.WinDLL | None = ctypes.WinDLL("shell32", use_last_error=True)
except Exception:
    _SHELL32 = None

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = wt.HANDLE(-4)
_E_ACCESSDENIED = -2147024891  # 0x80070005 as signed 32-bit HRESULT

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PW_RENDERFULLCONTENT = 2

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

ULONG_PTR = wt.WPARAM


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wt.DWORD),
        ("wParamL", wt.WORD),
        ("wParamH", wt.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wt.DWORD),
        ("union", _INPUTUNION),
    ]


user32.SendInput.argtypes = (wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wt.UINT
user32.PrintWindow.argtypes = (wt.HWND, wt.HDC, wt.UINT)
user32.PrintWindow.restype = wt.BOOL
user32.SendMessageW.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
user32.SendMessageW.restype = ctypes.c_ssize_t
user32.GetThreadDesktop.argtypes = (wt.DWORD,)
user32.GetThreadDesktop.restype = wt.HANDLE
user32.GetUserObjectInformationW.argtypes = (
    wt.HANDLE,
    ctypes.c_int,
    wt.LPVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
)
user32.GetUserObjectInformationW.restype = wt.BOOL
user32.AttachThreadInput.argtypes = (wt.DWORD, wt.DWORD, wt.BOOL)
user32.AttachThreadInput.restype = wt.BOOL
user32.SetProcessDPIAware.argtypes = ()
user32.SetProcessDPIAware.restype = wt.BOOL

_SET_PROCESS_DPI_CONTEXT = getattr(user32, "SetProcessDpiAwarenessContext", None)
if _SET_PROCESS_DPI_CONTEXT is not None:
    _SET_PROCESS_DPI_CONTEXT.argtypes = (wt.HANDLE,)
    _SET_PROCESS_DPI_CONTEXT.restype = wt.BOOL
_GET_THREAD_DPI_CONTEXT = getattr(user32, "GetThreadDpiAwarenessContext", None)
if _GET_THREAD_DPI_CONTEXT is not None:
    _GET_THREAD_DPI_CONTEXT.argtypes = ()
    _GET_THREAD_DPI_CONTEXT.restype = wt.HANDLE
_GET_AWARENESS_FROM_CONTEXT = getattr(user32, "GetAwarenessFromDpiAwarenessContext", None)
if _GET_AWARENESS_FROM_CONTEXT is not None:
    _GET_AWARENESS_FROM_CONTEXT.argtypes = (wt.HANDLE,)
    _GET_AWARENESS_FROM_CONTEXT.restype = ctypes.c_int

kernel32.GetCurrentThreadId.argtypes = ()
kernel32.GetCurrentThreadId.restype = wt.DWORD
kernel32.OpenProcess.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
kernel32.OpenProcess.restype = wt.HANDLE
kernel32.CloseHandle.argtypes = (wt.HANDLE,)
kernel32.CloseHandle.restype = wt.BOOL

advapi32.OpenProcessToken.argtypes = (wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.GetTokenInformation.argtypes = (
    wt.HANDLE,
    ctypes.c_int,
    wt.LPVOID,
    wt.DWORD,
    ctypes.POINTER(wt.DWORD),
)
advapi32.GetTokenInformation.restype = wt.BOOL

dwmapi.DwmGetWindowAttribute.argtypes = (wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD)
dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

if _SHCORE is not None:
    _SHCORE.SetProcessDpiAwareness.argtypes = (ctypes.c_int,)
    _SHCORE.SetProcessDpiAwareness.restype = ctypes.c_long
    _SHCORE.GetDpiForMonitor.argtypes = (
        wt.HANDLE,
        ctypes.c_int,
        ctypes.POINTER(wt.UINT),
        ctypes.POINTER(wt.UINT),
    )
    _SHCORE.GetDpiForMonitor.restype = ctypes.c_long

if _SHELL32 is not None:
    _SHELL32.IsUserAnAdmin.argtypes = ()
    _SHELL32.IsUserAnAdmin.restype = wt.BOOL


VK_MAP: dict[str, int] = {
    "ctrl": win32con.VK_CONTROL,
    "control": win32con.VK_CONTROL,
    "alt": win32con.VK_MENU,
    "shift": win32con.VK_SHIFT,
    "win": win32con.VK_LWIN,
    "enter": win32con.VK_RETURN,
    "return": win32con.VK_RETURN,
    "tab": win32con.VK_TAB,
    "escape": win32con.VK_ESCAPE,
    "esc": win32con.VK_ESCAPE,
    "backspace": win32con.VK_BACK,
    "delete": win32con.VK_DELETE,
    "del": win32con.VK_DELETE,
    "insert": win32con.VK_INSERT,
    "ins": win32con.VK_INSERT,
    "home": win32con.VK_HOME,
    "end": win32con.VK_END,
    "pageup": win32con.VK_PRIOR,
    "pgup": win32con.VK_PRIOR,
    "pagedown": win32con.VK_NEXT,
    "pgdn": win32con.VK_NEXT,
    "up": win32con.VK_UP,
    "down": win32con.VK_DOWN,
    "left": win32con.VK_LEFT,
    "right": win32con.VK_RIGHT,
    "space": win32con.VK_SPACE,
    "capslock": win32con.VK_CAPITAL,
    "numlock": win32con.VK_NUMLOCK,
    "scrolllock": win32con.VK_SCROLL,
    "pause": win32con.VK_PAUSE,
    "printscreen": win32con.VK_SNAPSHOT,
    "apps": win32con.VK_APPS,
}
for _i in range(1, 25):
    VK_MAP[f"f{_i}"] = getattr(win32con, f"VK_F{_i}", 0x70 + _i - 1)


def enable_dpi_awareness() -> bool:
    """Opt into per-monitor DPI awareness (PMv2 first) so UIA, capture, and SendInput match pixels."""
    if _SET_PROCESS_DPI_CONTEXT is not None:
        try:
            if _SET_PROCESS_DPI_CONTEXT(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
                return True
        except Exception:
            pass
    if _SHCORE is not None:
        try:
            hr = int(_SHCORE.SetProcessDpiAwareness(2))  # PROCESS_PER_MONITOR_DPI_AWARE
            if hr == 0:
                return True
            if hr == _E_ACCESSDENIED:
                if _GET_THREAD_DPI_CONTEXT is not None and _GET_AWARENESS_FROM_CONTEXT is not None:
                    return int(_GET_AWARENESS_FROM_CONTEXT(_GET_THREAD_DPI_CONTEXT())) >= 2
                return False
        except Exception:
            pass
    try:
        return bool(user32.SetProcessDPIAware())
    except Exception:
        return False


def is_current_process_elevated() -> bool:
    """Return True if the MCP server process is running with elevated privileges."""
    if _SHELL32 is None:
        return False
    try:
        return bool(_SHELL32.IsUserAnAdmin())
    except Exception:
        return False


def is_pid_elevated(pid: int) -> bool | None:
    """Best-effort check whether target PID has an elevated token (for UIPI hints)."""
    TOKEN_QUERY = 0x0008
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TokenElevation = 20

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h_proc:
        # Access denied when querying a higher-integrity/SYSTEM process from standard integrity
        return True if ctypes.get_last_error() == 5 else None
    h_tok = wt.HANDLE()
    try:
        if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(h_tok)):
            return True if ctypes.get_last_error() == 5 else None
        elevation = wt.DWORD()
        ret_len = wt.DWORD()
        ok = advapi32.GetTokenInformation(
            h_tok,
            TokenElevation,
            ctypes.byref(elevation),
            ctypes.sizeof(elevation),
            ctypes.byref(ret_len),
        )
        return bool(elevation.value) if ok else None
    finally:
        if h_tok:
            kernel32.CloseHandle(h_tok)
        kernel32.CloseHandle(h_proc)


def is_interactive_desktop() -> tuple[bool, str]:
    """Verify the process is attached to an interactive desktop (not Session 0)."""
    try:
        h_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        if not h_desk:
            return False, "No thread desktop attached (Session 0 or headless service)."
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD()
        UOI_NAME = 2
        if user32.GetUserObjectInformationW(h_desk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            name = buf.value
            if name.lower() != "default":
                return False, f"Active desktop is '{name}', expected 'Default' (screen may be locked/UAC)."
            return True, f"Interactive desktop '{name}'"
    except Exception as exc:
        return False, f"Desktop check failed: {exc}"
    return True, "Interactive desktop"


user32.OpenInputDesktop.argtypes = (wt.DWORD, wt.BOOL, wt.DWORD)
user32.OpenInputDesktop.restype = wt.HANDLE
user32.CloseDesktop.argtypes = (wt.HANDLE,)
user32.CloseDesktop.restype = wt.BOOL


def _desktop_name(h_desk: int) -> str | None:
    buf = ctypes.create_unicode_buffer(256)
    needed = wt.DWORD()
    if user32.GetUserObjectInformationW(h_desk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):  # UOI_NAME
        return buf.value
    return None


def input_desktop_status() -> tuple[bool, str]:
    """Return (usable, detail): is the desktop receiving the user's input the one this process runs on?

    Fails when the screen is locked, a UAC/secure prompt is up, or the server was started on a
    hidden desktop (e.g. an isolated agent terminal), where input and UIA silently go nowhere.
    """
    try:
        own = _desktop_name(user32.GetThreadDesktop(kernel32.GetCurrentThreadId()))
        h_input = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
        if not h_input:
            return False, "The input desktop is not accessible (screen locked or a secure UAC/credential prompt is up)."
        try:
            current = _desktop_name(h_input)
        finally:
            user32.CloseDesktop(h_input)
    except Exception as exc:  # pragma: no cover - defensive
        return True, f"Desktop check unavailable: {exc}"
    if own and current and own.lower() != current.lower():
        return False, (
            f"This server runs on desktop '{own}' but the user's input desktop is '{current}'. "
            "Start the MCP client on the normal desktop (not an isolated/background terminal)."
        )
    return True, f"Input desktop '{current or own}'"


def get_display_inventory() -> list[dict]:
    """Return physical display bounds and effective DPI scale."""
    monitors: list[dict] = []

    for idx, (hmon, _, rect) in enumerate(win32api.EnumDisplayMonitors()):
        info = win32api.GetMonitorInfo(hmon)
        left, top, right, bottom = rect
        dpi_x = wt.UINT(96)
        dpi_y = wt.UINT(96)
        if _SHCORE is not None:
            try:
                hr = int(_SHCORE.GetDpiForMonitor(wt.HANDLE(int(hmon)), 0, ctypes.byref(dpi_x), ctypes.byref(dpi_y)))
                if hr != 0:
                    dpi_x.value = 96
            except Exception:
                dpi_x.value = 96
        monitors.append(
            {
                "index": idx,
                "device": info.get("Device", ""),
                "primary": bool(info.get("Flags", 0) & 1),
                "bounds": [left, top, right - left, bottom - top],
                "dpi": dpi_x.value,
                "scale": round(dpi_x.value / 96.0, 2),
            }
        )
    return monitors


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if a top-level window is DWM-cloaked (hidden UWP/virtual desktop)."""
    cloaked = wt.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(
        wt.HWND(hwnd),
        wt.DWORD(DWMWA_CLOAKED),
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return hr == 0 and cloaked.value != 0


def format_hwnd(hwnd: int) -> str:
    """Format an HWND integer as canonical hex window_id."""
    return f"0x{hwnd:08X}"


def parse_hwnd(window_id: str) -> int:
    """Parse a hex or decimal window_id into an HWND integer."""
    val = window_id.strip()
    return int(val, 16) if val.lower().startswith("0x") else int(val, 10)


def get_visible_window_bounds(hwnd: int) -> list[int] | None:
    """Return true visible frame bounds [x, y, w, h] via DWM (excluding shadow borders), clipped across spanned monitors."""
    if not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
        return None
    if win32gui.IsIconic(hwnd) or is_window_cloaked(hwnd):
        return None

    rect = wt.RECT()
    left = top = right = bottom = 0
    used_dwm = False
    hr = dwmapi.DwmGetWindowAttribute(
        wt.HWND(hwnd),
        wt.DWORD(DWMWA_EXTENDED_FRAME_BOUNDS),
        ctypes.byref(rect),
        ctypes.sizeof(rect),
    )
    if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
        left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        used_dwm = True
    else:
        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except Exception:
            return None

    try:
        min_overlap = 0 if used_dwm else 16
        spanned: list[tuple[int, int, int, int]] = []
        for hmon, _, _ in win32api.EnumDisplayMonitors():
            ml, mt, mr, mb = win32api.GetMonitorInfo(hmon)["Monitor"]
            iw = min(right, int(mr)) - max(left, int(ml))
            ih = min(bottom, int(mb)) - max(top, int(mt))
            if iw > min_overlap and ih > min_overlap:
                spanned.append((int(ml), int(mt), int(mr), int(mb)))

        if not spanned:
            MONITOR_DEFAULTTONEAREST = 2
            hmon = win32api.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
            if hmon:
                ml, mt, mr, mb = win32api.GetMonitorInfo(hmon)["Monitor"]
                spanned.append((int(ml), int(mt), int(mr), int(mb)))

        if spanned:
            left = max(left, min(m[0] for m in spanned))
            top = max(top, min(m[1] for m in spanned))
            right = min(right, max(m[2] for m in spanned))
            bottom = min(bottom, max(m[3] for m in spanned))
    except Exception:
        pass

    w, h = right - left, bottom - top
    if w <= 20 or h <= 20:
        return None
    return [left, top, w, h]


def _resolve_process_name(pid: int) -> str:
    try:
        return psutil.Process(pid).name()
    except Exception:
        return f"pid:{pid}"


def inspect_window_by_hwnd(hwnd: int, check_elevation: bool = True) -> WindowInfo | None:
    """Inspect a specific visible top-level or popup HWND directly, including titleless popups."""
    if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
        return None
    if is_window_cloaked(hwnd):
        return None
    minimized = bool(win32gui.IsIconic(hwnd))
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
    except Exception:
        return None

    width, height = right - left, bottom - top
    if not minimized and (width <= 1 or height <= 1):
        return None

    try:
        cls = win32gui.GetClassName(hwnd) or ""
    except Exception:
        cls = ""

    raw_title = win32gui.GetWindowText(hwnd) or ""
    title = raw_title if raw_title.strip() else cls
    app_name = _resolve_process_name(pid)
    elevated = is_pid_elevated(pid) if check_elevation else None
    fg_hwnd = win32gui.GetForegroundWindow()

    return WindowInfo(
        window_id=format_hwnd(hwnd),
        title=title,
        app=app_name,
        pid=pid,
        bounds=[left, top, width, height],
        is_foreground=(hwnd == fg_hwnd),
        is_minimized=minimized,
        is_elevated=elevated,
        class_name=cls,
    )


def enumerate_windows(
    app_filter: str | None = None,
    include_minimized: bool = False,
    check_elevation: bool = True,
) -> list[WindowInfo]:
    """Enumerate visible top-level windows in z-order (front-to-back)."""
    fg_hwnd = win32gui.GetForegroundWindow()
    results: list[WindowInfo] = []
    filter_lower = app_filter.strip().lower() if app_filter else None
    proc_cache: dict[int, str] = {}
    elev_cache: dict[int, bool | None] = {}

    def _callback(hwnd: int, _: int) -> bool:
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if is_window_cloaked(hwnd):
                return True
            minimized = bool(win32gui.IsIconic(hwnd))
            if minimized and not include_minimized:
                return True
            title = win32gui.GetWindowText(hwnd) or ""
            if not title.strip():
                return True
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            width, height = right - left, bottom - top
            if not minimized and (width <= 1 or height <= 1):
                return True

            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid not in proc_cache:
                proc_cache[pid] = _resolve_process_name(pid)
            app_name = proc_cache[pid]

            if filter_lower and (filter_lower not in app_name.lower() and filter_lower not in title.lower()):
                return True

            if check_elevation and pid not in elev_cache:
                elev_cache[pid] = is_pid_elevated(pid)

            try:
                cls = win32gui.GetClassName(hwnd)
            except Exception:
                cls = ""
        except Exception:
            return True

        results.append(
            WindowInfo(
                window_id=format_hwnd(hwnd),
                title=title,
                app=app_name,
                pid=pid,
                bounds=[left, top, width, height],
                is_foreground=(hwnd == fg_hwnd),
                is_minimized=minimized,
                is_elevated=elev_cache.get(pid),
                class_name=cls,
            )
        )
        return True

    win32gui.EnumWindows(_callback, 0)
    return results


_POPUP_IGNORE_CLASSES = {
    "tooltips_class32",
    "sysshadow",
    "ime",
    "msctfime ui",
    "systemoperatoroverlay",
}
_POPUP_CLASSES = {
    "#32768",
    "#32770",
    "chrome_widgetwin_2",
    "xaml_windowedpopupclass",
    "popuphost",
}


def find_owned_popups(target_hwnd: int, target_pid: int) -> list[dict]:
    """Find visible popup, menu, or modal dialog windows owned by or floating over target_hwnd."""
    surfaces: list[dict] = []

    def _cb(hwnd: int, _: int) -> bool:
        if hwnd == target_hwnd or not win32gui.IsWindowVisible(hwnd):
            return True
        if is_window_cloaked(hwnd) or win32gui.IsIconic(hwnd):
            return True
        try:
            owner = win32gui.GetWindow(hwnd, win32con.GW_OWNER)
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            cls = win32gui.GetClassName(hwnd) or ""
            cls_l = cls.lower()
            if cls_l in _POPUP_IGNORE_CLASSES or cls_l.startswith(("systemoperatoroverlay", "systemoperatorbar")):
                return True
            style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
            exstyle = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except Exception:
            return True

        w, h = right - left, bottom - top
        if w < 16 or h < 16:
            return True

        is_owned = owner == target_hwnd
        same_pid = pid == target_pid
        is_popup_class = (
            cls_l in _POPUP_CLASSES or "popup" in cls_l or "menu" in cls_l or "dialog" in cls_l
        )
        is_floating_popup = bool(style & win32con.WS_POPUP) and not bool(style & win32con.WS_MINIMIZEBOX)

        if not (is_owned or (same_pid and (owner != 0 or is_popup_class or is_floating_popup))):
            return True

        title = (win32gui.GetWindowText(hwnd) or "").strip()
        surfaces.append(
            {
                "window_id": format_hwnd(hwnd),
                "title": title or cls,
                "class_name": cls,
                "bounds": [left, top, w, h],
                "owned": is_owned,
                "is_modal_candidate": bool(
                    is_owned or cls_l in ("#32770", "#32768") or (exstyle & win32con.WS_EX_DLGMODALFRAME)
                ),
            }
        )
        return True

    try:
        win32gui.EnumWindows(_cb, 0)
    except Exception:
        return []
    return surfaces


def _is_blank_image(img: Image.Image) -> bool:
    """Return True if an image is uniform black/solid (failed PrintWindow)."""
    extrema = img.convert("RGB").getextrema()
    return all(lo == hi for lo, hi in extrema)


def capture_window_png(
    hwnd: int,
    region: list[int] | None = None,
    max_width: int = 1280,
    image_format: str = "jpeg",
) -> tuple[str | Image.Image, list[int], list[int], str] | None:
    """Capture window pixels (optionally cropped to screen region [x,y,w,h]) via PrintWindow with screen-crop fallback.

    image_format: "jpeg" for model-facing screenshots (small), "png" for lossless output, "raw" for internal RGB comparisons.
    """
    if not hwnd or not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
        return None
    try:
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    except Exception:
        return None
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        return None

    crop_box: tuple[int, int, int, int] | None = None
    if region is not None:
        if len(region) != 4:
            logger.warning("Ignoring capture_window_png with invalid region length: %r", region)
            return None
        rx, ry, rw, rh = (int(region[0]), int(region[1]), int(region[2]), int(region[3]))
        if rw <= 0 or rh <= 0:
            logger.warning("Ignoring capture_window_png with non-positive region size: %r", region)
            return None
        crop_left = max(left, rx)
        crop_top = max(top, ry)
        crop_right = min(right, rx + rw)
        crop_bottom = min(bottom, ry + rh)
        if crop_right <= crop_left or crop_bottom <= crop_top:
            logger.warning(
                "Capture region %r does not overlap window bounds [%d, %d, %d, %d].",
                region,
                left,
                top,
                width,
                height,
            )
            return None
        crop_box = (crop_left, crop_top, crop_right, crop_bottom)

    img: Image.Image | None = None
    source = "print_window"

    # 1. Background-safe GDI PrintWindow
    hwnd_dc = None
    mfc_dc = None
    save_dc = None
    bmp = None
    old_bmp = None
    try:
        hwnd_dc = win32gui.GetWindowDC(hwnd)
        if not hwnd_dc:
            raise RuntimeError("GetWindowDC returned null")
        mfc_dc = win32ui.CreateDCFromHandle(hwnd_dc)
        save_dc = mfc_dc.CreateCompatibleDC()
        bmp = win32ui.CreateBitmap()
        bmp.CreateCompatibleBitmap(mfc_dc, width, height)
        old_bmp = save_dc.SelectObject(bmp)
        ok = bool(user32.PrintWindow(hwnd, save_dc.GetSafeHdc(), PW_RENDERFULLCONTENT))
        if ok:
            bmp_info = bmp.GetInfo()
            bmp_bits = bmp.GetBitmapBits(True)
            candidate = Image.frombuffer(
                "RGB",
                (bmp_info["bmWidth"], bmp_info["bmHeight"]),
                bmp_bits,
                "raw",
                "BGRX",
                0,
                1,
            )
            if not _is_blank_image(candidate):
                img = candidate
    except Exception:
        img = None
    finally:
        if save_dc is not None and old_bmp is not None:
            try:
                save_dc.SelectObject(old_bmp)
            except Exception:
                pass
        if save_dc is not None:
            try:
                save_dc.DeleteDC()
            except Exception:
                pass
        if bmp is not None:
            try:
                win32gui.DeleteObject(bmp.GetHandle())
            except Exception:
                pass
        if hwnd_dc is not None:
            try:
                win32gui.ReleaseDC(hwnd, hwnd_dc)
            except Exception:
                pass

    # 2. Screen-region fallback when foreground or PrintWindow failed
    if img is None:
        try:
            from .overlay import clean_screen_crop
            with clean_screen_crop():
                img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
            source = "screen_crop"
        except Exception:
            return None

    capture_bounds = [left, top, width, height]
    if crop_box is not None:
        crop_left, crop_top, crop_right, crop_bottom = crop_box
        img = img.crop((crop_left - left, crop_top - top, crop_right - left, crop_bottom - top))
        capture_bounds = [crop_left, crop_top, crop_right - crop_left, crop_bottom - crop_top]

    max_w = max(1, int(max_width))
    if img.width > max_w:
        scale = max_w / float(img.width)
        new_h = max(1, int(round(img.height * scale)))
        img = img.resize((max_w, new_h), Image.Resampling.LANCZOS)

    if image_format == "raw":
        return img.convert("RGB"), [img.width, img.height], capture_bounds, source
    buf = io.BytesIO()
    if image_format == "png":
        img.save(buf, format="PNG", compress_level=1)
    else:
        img.convert("RGB").save(buf, format="JPEG", quality=75)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return b64, [img.width, img.height], capture_bounds, source


def images_differ(
    b64_a: str | Image.Image | None,
    b64_b: str | Image.Image | None,
    min_changed_pixels: int = 24,
    channel_noise: int = 4,
) -> bool | None:
    """Return True if two RGB frames or base64 PNGs differ visually beyond minor caret/render noise, None if incomparable."""
    if not b64_a or not b64_b:
        return None
    try:
        im_a = b64_a if isinstance(b64_a, Image.Image) else Image.open(io.BytesIO(base64.b64decode(b64_a))).convert("RGB")
        im_b = b64_b if isinstance(b64_b, Image.Image) else Image.open(io.BytesIO(base64.b64decode(b64_b))).convert("RGB")
        if im_a.size != im_b.size:
            return True
        diff = ImageChops.difference(im_a, im_b)
        if diff.getbbox() is None:
            return False
        noise = max(0, int(channel_noise))
        if noise > 0:
            lut = [0 if idx <= noise else 255 for idx in range(256)] * 3
            mask = diff.point(lut).convert("L")
        else:
            mask = diff.convert("L")
        total_pixels = im_a.width * im_a.height
        changed_pixels = total_pixels - mask.histogram()[0]
        threshold = min(max(1, int(min_changed_pixels)), max(1, total_pixels // 200))
        return changed_pixels >= threshold
    except Exception:
        return None


def _send_inputs(inputs: list[INPUT]) -> int:
    if not inputs:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    return int(user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))


def _normalize_abs_coords(x: int, y: int) -> tuple[int, int]:
    vx = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
    vy = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
    vw = max(1, win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN))
    vh = max(1, win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN))
    nx = int(round(((x - vx) * 65535) / max(1, vw - 1)))
    ny = int(round(((y - vy) * 65535) / max(1, vh - 1)))
    return max(0, min(65535, nx)), max(0, min(65535, ny))


def focus_hwnd_foreground(hwnd: int) -> tuple[bool, int | None]:
    """Bring hwnd to foreground using AttachThreadInput fallback, returning previous fg HWND."""
    prev_fg = win32gui.GetForegroundWindow()
    if prev_fg == hwnd:
        return True, prev_fg
    try:
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid, _ = win32process.GetWindowThreadProcessId(prev_fg) if prev_fg else (0, 0)
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            win32gui.SetForegroundWindow(hwnd)
            win32gui.BringWindowToTop(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.05)
        return win32gui.GetForegroundWindow() == hwnd, prev_fg
    except Exception:
        return False, prev_fg


def restore_foreground(prev_fg: int | None) -> None:
    """Best-effort restoration of the user's previous foreground window."""
    if not prev_fg or not win32gui.IsWindow(prev_fg):
        return
    try:
        cur_tid = kernel32.GetCurrentThreadId()
        fg_hwnd = win32gui.GetForegroundWindow()
        fg_tid, _ = win32process.GetWindowThreadProcessId(fg_hwnd) if fg_hwnd else (0, 0)
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            win32gui.SetForegroundWindow(prev_fg)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
    except Exception:
        pass


def send_mouse_move(x: int, y: int) -> bool:
    """Move the physical mouse pointer to (x, y) via SendInput (for hover menus)."""
    nx, ny = _normalize_abs_coords(x, y)
    ev = INPUT(
        type=INPUT_MOUSE,
        union=_INPUTUNION(
            mi=MOUSEINPUT(
                dx=nx,
                dy=ny,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )
    return _send_inputs([ev]) == 1


def post_win32_hover(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """Post background WM_MOUSEMOVE to a child Win32 control HWND."""
    try:
        cx, cy = win32gui.ScreenToClient(hwnd, (screen_x, screen_y))
        lparam = win32api.MAKELONG(cx & 0xFFFF, cy & 0xFFFF)
        win32gui.PostMessage(hwnd, win32con.WM_MOUSEMOVE, 0, lparam)
        return True
    except Exception:
        return False


# Put the user's pointer back after foreground mouse input (hover never parks).
PARK_CURSOR = os.environ.get("SYSTEM_OPERATOR_PARK_CURSOR", "1").strip() != "0"


def _cursor_pos() -> tuple[int, int] | None:
    try:
        return tuple(win32api.GetCursorPos())  # type: ignore[return-value]
    except Exception:
        return None


def _park_cursor(saved: tuple[int, int] | None) -> None:
    if PARK_CURSOR and saved is not None:
        time.sleep(0.03)  # let the target read the click before the pointer leaves
        try:
            win32api.SetCursorPos(saved)
        except Exception:
            pass


def send_mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> bool:
    """Click at physical screen coordinates via SendInput, then return the pointer."""
    saved = _cursor_pos()
    try:
        return _send_mouse_click(x, y, button, clicks)
    finally:
        _park_cursor(saved)


def _send_mouse_click(x: int, y: int, button: str = "left", clicks: int = 1) -> bool:
    nx, ny = _normalize_abs_coords(x, y)
    btn_flags = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))

    events = [
        INPUT(
            type=INPUT_MOUSE,
            union=_INPUTUNION(
                mi=MOUSEINPUT(
                    dx=nx,
                    dy=ny,
                    mouseData=0,
                    dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        )
    ]
    for _ in range(max(1, clicks)):
        events.append(
            INPUT(
                type=INPUT_MOUSE,
                union=_INPUTUNION(mi=MOUSEINPUT(dx=nx, dy=ny, mouseData=0, dwFlags=btn_flags[0], time=0, dwExtraInfo=0)),
            )
        )
        events.append(
            INPUT(
                type=INPUT_MOUSE,
                union=_INPUTUNION(mi=MOUSEINPUT(dx=nx, dy=ny, mouseData=0, dwFlags=btn_flags[1], time=0, dwExtraInfo=0)),
            )
        )
    sent = _send_inputs(events)
    return sent == len(events)


def send_mouse_scroll(x: int, y: int, direction: str, amount: int) -> bool:
    """Send physical scroll wheel ticks at (x, y) via SendInput, then return the pointer."""
    if direction not in ("up", "down", "left", "right"):
        return False
    saved = _cursor_pos()
    try:
        return _send_mouse_scroll(x, y, direction, amount)
    finally:
        _park_cursor(saved)


def _send_mouse_scroll(x: int, y: int, direction: str, amount: int) -> bool:
    nx, ny = _normalize_abs_coords(x, y)
    delta_unit = 120 * max(1, amount)
    if direction in ("up", "down"):
        flag = MOUSEEVENTF_WHEEL
        data = delta_unit if direction == "up" else (-delta_unit & 0xFFFFFFFF)
    else:
        flag = MOUSEEVENTF_HWHEEL
        data = delta_unit if direction == "right" else (-delta_unit & 0xFFFFFFFF)

    events = [
        INPUT(
            type=INPUT_MOUSE,
            union=_INPUTUNION(
                mi=MOUSEINPUT(
                    dx=nx,
                    dy=ny,
                    mouseData=0,
                    dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                    time=0,
                    dwExtraInfo=0,
                )
            ),
        ),
        INPUT(
            type=INPUT_MOUSE,
            union=_INPUTUNION(mi=MOUSEINPUT(dx=0, dy=0, mouseData=data, dwFlags=flag, time=0, dwExtraInfo=0)),
        ),
    ]
    return _send_inputs(events) == len(events)


def send_mouse_drag(x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> bool:
    """Perform smooth left-button drag from (x1, y1) to (x2, y2), then return the pointer."""
    saved = _cursor_pos()
    try:
        return _send_mouse_drag(x1, y1, x2, y2, steps)
    finally:
        _park_cursor(saved)


def _send_mouse_drag(x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> bool:
    nx1, ny1 = _normalize_abs_coords(x1, y1)
    move_start = INPUT(
        type=INPUT_MOUSE,
        union=_INPUTUNION(
            mi=MOUSEINPUT(
                dx=nx1,
                dy=ny1,
                mouseData=0,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                time=0,
                dwExtraInfo=0,
            )
        ),
    )
    down = INPUT(
        type=INPUT_MOUSE,
        union=_INPUTUNION(mi=MOUSEINPUT(dx=nx1, dy=ny1, mouseData=0, dwFlags=MOUSEEVENTF_LEFTDOWN, time=0, dwExtraInfo=0)),
    )
    if _send_inputs([move_start, down]) != 2:
        return False

    step_ok = True
    released = False
    try:
        total_steps = max(2, steps)
        for step in range(1, total_steps + 1):
            t = step / float(total_steps)
            cx = int(round(x1 + (x2 - x1) * t))
            cy = int(round(y1 + (y2 - y1) * t))
            ncx, ncy = _normalize_abs_coords(cx, cy)
            sent = _send_inputs(
                [
                    INPUT(
                        type=INPUT_MOUSE,
                        union=_INPUTUNION(
                            mi=MOUSEINPUT(
                                dx=ncx,
                                dy=ncy,
                                mouseData=0,
                                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                                time=0,
                                dwExtraInfo=0,
                            )
                        ),
                    )
                ]
            )
            if sent != 1:
                step_ok = False
                break
            time.sleep(0.01)
    finally:
        nx2, ny2 = _normalize_abs_coords(x2, y2)
        up = INPUT(
            type=INPUT_MOUSE,
            union=_INPUTUNION(mi=MOUSEINPUT(dx=nx2, dy=ny2, mouseData=0, dwFlags=MOUSEEVENTF_LEFTUP, time=0, dwExtraInfo=0)),
        )
        released = _send_inputs([up]) == 1
    return step_ok and released


def send_unicode_text(text: str) -> bool:
    """Type arbitrary Unicode text via SendInput KEYEVENTF_UNICODE (UTF-16 units)."""
    events: list[INPUT] = []
    # Encode in UTF-16LE to support surrogate pairs cleanly on Windows
    raw = text.encode("utf-16-le")
    for idx in range(0, len(raw), 2):
        code_unit = int.from_bytes(raw[idx : idx + 2], "little")
        if code_unit == 0x000A:  # newline -> Enter
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=win32con.VK_RETURN, wScan=0, dwFlags=0, time=0, dwExtraInfo=0))))
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=win32con.VK_RETURN, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))))
        elif code_unit == 0x000D:
            continue
        else:
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=0))))
            events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=0))))
    if not events:
        return True
    # Send in chunks to avoid input buffer drops on very long strings
    chunk_size = 64
    for pos in range(0, len(events), chunk_size):
        chunk = events[pos : pos + chunk_size]
        if _send_inputs(chunk) != len(chunk):
            return False
        time.sleep(0.005)
    return True


_TEXT_CLIP_FORMATS = {1, 7, 13, 16}  # CF_TEXT, CF_OEMTEXT, CF_UNICODETEXT, CF_LOCALE


def _open_clipboard(retries: int = 10) -> bool:
    for _ in range(retries):
        try:
            win32clipboard.OpenClipboard()
            return True
        except Exception:
            time.sleep(0.02)
    return False


def paste_text(text: str) -> bool | None:
    """Paste text via the clipboard (Ctrl+V), restoring the user's previous text clipboard.

    Returns None without touching anything when the clipboard holds non-text data (images,
    files, rich formats) that cannot be restored faithfully; the caller should type instead.
    The pasted text is excluded from Windows clipboard history and cloud sync.
    """
    if not _open_clipboard():
        return None
    try:
        formats: set[int] = set()
        fmt = 0
        while True:
            fmt = win32clipboard.EnumClipboardFormats(fmt)
            if not fmt:
                break
            formats.add(fmt)
        if formats - _TEXT_CLIP_FORMATS:
            return None
        previous = win32clipboard.GetClipboardData(13) if 13 in formats else None
        win32clipboard.EmptyClipboard()
        win32clipboard.SetClipboardData(13, text)
        for name in ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"):
            try:
                win32clipboard.SetClipboardData(win32clipboard.RegisterClipboardFormat(name), b"\x00\x00\x00\x00")
            except Exception:
                pass
    finally:
        win32clipboard.CloseClipboard()
    ok, _ = send_key_chord("ctrl+v")
    time.sleep(0.15)  # the target reads the clipboard asynchronously
    if _open_clipboard():
        try:
            win32clipboard.EmptyClipboard()
            if previous is not None:
                win32clipboard.SetClipboardData(13, previous)
        finally:
            win32clipboard.CloseClipboard()
    return ok


def _split_chord_tokens(normalized_keys: str) -> list[str]:
    """Split a key chord string while preserving literal '+' keys such as 'ctrl++' or '+'."""
    s = normalized_keys.strip()
    if not s:
        return []
    tokens: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        if s[i] == "+":
            tokens.append("+")
            i += 1
        else:
            start = i
            while i < n and s[i] != "+":
                i += 1
            tok = s[start:i].strip()
            if tok:
                tokens.append(tok)
        while i < n and s[i].isspace():
            i += 1
        if i < n and s[i] == "+":
            i += 1
    return tokens


def _resolve_vk(token: str) -> tuple[int, int] | None:
    """Return (virtual_key, shift_mask) for a key token."""
    low = token.lower()
    if low in VK_MAP:
        return VK_MAP[low], 0
    if len(token) == 1:
        vk = win32api.VkKeyScan(token)
        if vk != -1:
            return vk & 0xFF, (vk >> 8) & 0x07
    return None


def send_key_chord(normalized_keys: str) -> tuple[bool, str | None]:
    """Send a normalized key chord like 'ctrl+s' or 'enter' via SendInput."""
    tokens = _split_chord_tokens(normalized_keys)
    if not tokens:
        return False, f"Empty key chord '{normalized_keys}'."

    vks: list[int] = []
    for tok in tokens:
        resolved = _resolve_vk(tok)
        if resolved is None:
            return False, f"Unknown key token '{tok}' in shortcut '{normalized_keys}'."
        vk, shift_mask = resolved
        if (shift_mask & 0x01) and win32con.VK_SHIFT not in vks:
            vks.append(win32con.VK_SHIFT)
        if (shift_mask & 0x02) and win32con.VK_CONTROL not in vks:
            vks.append(win32con.VK_CONTROL)
        if (shift_mask & 0x04) and win32con.VK_MENU not in vks:
            vks.append(win32con.VK_MENU)
        if vk not in vks:
            vks.append(vk)

    extended = {
        win32con.VK_INSERT,
        win32con.VK_DELETE,
        win32con.VK_HOME,
        win32con.VK_END,
        win32con.VK_PRIOR,
        win32con.VK_NEXT,
        win32con.VK_UP,
        win32con.VK_DOWN,
        win32con.VK_LEFT,
        win32con.VK_RIGHT,
        win32con.VK_LWIN,
        win32con.VK_RWIN,
        win32con.VK_APPS,
        win32con.VK_SNAPSHOT,
        win32con.VK_RCONTROL,
        win32con.VK_RMENU,
        win32con.VK_DIVIDE,
        win32con.VK_NUMLOCK,
    }
    events: list[INPUT] = []
    for vk in vks:
        flags = KEYEVENTF_EXTENDEDKEY if vk in extended else 0
        events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0))))
    for vk in reversed(vks):
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in extended else 0)
        events.append(INPUT(type=INPUT_KEYBOARD, union=_INPUTUNION(ki=KEYBDINPUT(wVk=vk, wScan=0, dwFlags=flags, time=0, dwExtraInfo=0))))

    ok = _send_inputs(events) == len(events)
    return ok, None if ok else "SendInput rejected key chord (check UIPI / desktop lock)."


def is_button_hwnd(hwnd: int) -> bool:
    """True for native push-button windows (Win32 'Button', WinForms '...BUTTON...')."""
    try:
        return "button" in (win32gui.GetClassName(hwnd) or "").lower()
    except Exception:
        return False


def post_button_click(hwnd: int) -> bool:
    """Post BM_CLICK to a native button: asynchronous and independent of mouse capture.

    Raw posted WM_LBUTTONDOWN/UP pairs lose clicks when capture changes (measured 18/25 vs 25/25).
    """
    try:
        win32gui.PostMessage(hwnd, win32con.BM_CLICK, 0, 0)
        return True
    except Exception:
        return False


def post_win32_click(hwnd: int, screen_x: int, screen_y: int) -> bool:
    """Post a background WM_LBUTTONDOWN/UP click to a child Win32 control HWND."""
    try:
        cx, cy = win32gui.ScreenToClient(hwnd, (screen_x, screen_y))
        lparam = win32api.MAKELONG(cx & 0xFFFF, cy & 0xFFFF)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, lparam)
        win32gui.PostMessage(hwnd, win32con.WM_LBUTTONUP, 0, lparam)
        return True
    except Exception:
        return False


def send_win32_set_text(hwnd: int, text: str) -> tuple[bool, str | None]:
    """Set text on a classic Win32 Edit/RichEdit control in the background and verify."""
    try:
        buf_in = ctypes.create_unicode_buffer(text)
        res = user32.SendMessageW(hwnd, win32con.WM_SETTEXT, 0, ctypes.addressof(buf_in))
        if res == 0:
            return False, None
        length = int(user32.SendMessageW(hwnd, win32con.WM_GETTEXTLENGTH, 0, 0))
        read_buf = ctypes.create_unicode_buffer(max(1, length + 2))
        user32.SendMessageW(hwnd, win32con.WM_GETTEXT, length + 1, ctypes.addressof(read_buf))
        return True, read_buf.value
    except Exception:
        return False, None


def post_win32_scroll(hwnd: int, screen_x: int, screen_y: int, direction: str, amount: int) -> bool:
    """Post WM_MOUSEWHEEL / WM_MOUSEHWHEEL to a target HWND in background."""
    if direction not in ("up", "down", "left", "right"):
        return False
    try:
        delta = 120 * max(1, amount)
        if direction == "down":
            delta = -delta
        elif direction == "left":
            delta = -delta
        msg = win32con.WM_MOUSEWHEEL if direction in ("up", "down") else 0x020E  # WM_MOUSEHWHEEL
        wparam = win32api.MAKELONG(0, delta & 0xFFFF)
        lparam = win32api.MAKELONG(screen_x & 0xFFFF, screen_y & 0xFFFF)
        win32gui.PostMessage(hwnd, msg, wparam, lparam)
        return True
    except Exception:
        return False
