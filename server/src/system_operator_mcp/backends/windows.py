"""Native Windows UI Automation + Win32 background-first desktop backend."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import shutil
import subprocess
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import base64
import io

import comtypes
from PIL import Image
import comtypes.client as cc
import psutil
import win32con
import win32gui
import win32process

from ..models import (
    ActionResult,
    AppInfo,
    CaptureMode,
    CaptureResult,
    CoordinateSpace,
    DeliveryMode,
    ElementNode,
    EscalationHint,
    MouseButton,
    ScrollDirection,
    WindowInfo,
)
from ..safety import SafetyGuard, SafetyViolation
from ..snapshots import SnapshotRecord, SnapshotResolutionError, SnapshotStore, diff_elements
from . import win32_input
from .base import DesktopBackend
from .ocr import read_text_lines
from .overlay import VisualOverlay
from .win32_input import (
    capture_window_png,
    enable_dpi_awareness,
    enumerate_windows,
    find_owned_popups,
    focus_hwnd_foreground,
    format_hwnd,
    get_display_inventory,
    get_visible_window_bounds,
    images_differ,
    is_current_process_elevated,
    input_desktop_status,
    is_interactive_desktop,
    is_pid_elevated,
    is_window_cloaked,
    parse_hwnd,
    is_button_hwnd,
    post_button_click,
    post_win32_click,
    post_win32_hover,
    post_win32_scroll,
    restore_foreground,
    send_key_chord,
    send_mouse_click,
    send_mouse_drag,
    send_mouse_move,
    send_mouse_scroll,
    paste_text,
    send_unicode_text,
    send_win32_set_text,
)

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_user32.WindowFromPoint.argtypes = (wt.POINT,)
_user32.WindowFromPoint.restype = wt.HWND
_user32.GetAncestor.argtypes = (wt.HWND, wt.UINT)
_user32.GetAncestor.restype = wt.HWND
_GA_ROOT = 2

CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

INTERACTIVE_ROLES = frozenset(
    {
        "Button",
        "CheckBox",
        "ComboBox",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "Slider",
        "Spinner",
        "TabItem",
        "TreeItem",
        "Document",
        "SplitButton",
    }
)

# Longer text goes through the clipboard (one Ctrl+V) instead of per-character SendInput.
PASTE_MIN_CHARS = int(os.environ.get("SYSTEM_OPERATOR_PASTE_MIN_CHARS", "120") or "120")

_UIA_MOD_LOCK = threading.Lock()
_UIA_MOD: Any = None


_UIA_E_TIMEOUT = -2146233083  # 0x80131505


def _is_uia_timeout(exc: BaseException) -> bool:
    code = getattr(exc, "hresult", None)
    if code is None and getattr(exc, "args", None):
        code = exc.args[0]
    return code == _UIA_E_TIMEOUT


def _get_uia_module() -> Any:
    global _UIA_MOD
    with _UIA_MOD_LOCK:
        if _UIA_MOD is None:
            cc.GetModule("UIAutomationCore.dll")
            from comtypes.gen import UIAutomationClient as uia  # type: ignore

            _UIA_MOD = uia
    return _UIA_MOD


class WindowsBackend(DesktopBackend):
    """Windows 10/11 native UIA + Win32 backend."""

    def __init__(self, safety: SafetyGuard | None = None, overlay: VisualOverlay | None = None) -> None:
        enable_dpi_awareness()
        self._tls = threading.local()
        self._self_elevated = is_current_process_elevated()
        self._safety = safety or SafetyGuard()
        self._overlay = overlay or VisualOverlay(bounds_resolver=get_visible_window_bounds)

    def _uia(self) -> tuple[Any, Any]:
        """Return (uia_client, uia_module) initialized for the current OS thread."""
        if not getattr(self._tls, "initialized", False):
            try:
                comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            except Exception:
                try:
                    comtypes.CoInitialize()
                except Exception:
                    pass
            uia_mod = _get_uia_module()
            client: Any = None
            c8_cls = getattr(uia_mod, "CUIAutomation8", None)
            i2_iface = getattr(uia_mod, "IUIAutomation2", None)
            if c8_cls is not None and i2_iface is not None:
                try:
                    client = cc.CreateObject(c8_cls._reg_clsid_, interface=i2_iface)
                    try:
                        client.ConnectionTimeout = 1000
                        client.TransactionTimeout = 3000
                    except Exception:
                        pass
                    i6_iface = getattr(uia_mod, "IUIAutomation6", None)
                    rec_opt = getattr(uia_mod, "ConnectionRecoveryBehaviorOptions_Enabled", None)
                    if i6_iface is not None and rec_opt is not None:
                        try:
                            c6 = client.QueryInterface(i6_iface)
                            c6.ConnectionRecoveryBehavior = rec_opt
                        except Exception:
                            pass
                except Exception:
                    client = None
            if client is None:
                client = cc.CreateObject(
                    uia_mod.CUIAutomation._reg_clsid_,
                    interface=uia_mod.IUIAutomation,
                )
            cache_req = self._build_cache_request(client, uia_mod)
            self._tls.uia_mod = uia_mod
            self._tls.client = client
            self._tls.cache_req = cache_req
            self._tls.initialized = True
        return self._tls.client, self._tls.uia_mod

    def _cache_req(self) -> Any | None:
        self._uia()
        return getattr(self._tls, "cache_req", None)

    @staticmethod
    def _build_cache_request(client: Any, uia_mod: Any) -> Any | None:
        """Create a thread-local UIA CacheRequest bundling core props + pattern availability."""
        try:
            cr = client.CreateCacheRequest()
            for prop_name in (
                "UIA_RuntimeIdPropertyId",
                "UIA_ControlTypePropertyId",
                "UIA_NamePropertyId",
                "UIA_AutomationIdPropertyId",
                "UIA_ClassNamePropertyId",
                "UIA_BoundingRectanglePropertyId",
                "UIA_IsEnabledPropertyId",
                "UIA_HasKeyboardFocusPropertyId",
                "UIA_IsOffscreenPropertyId",
                "UIA_NativeWindowHandlePropertyId",
                "UIA_ValueValuePropertyId",
                "UIA_ToggleToggleStatePropertyId",
                "UIA_IsValuePatternAvailablePropertyId",
                "UIA_IsInvokePatternAvailablePropertyId",
                "UIA_IsTogglePatternAvailablePropertyId",
                "UIA_IsSelectionItemPatternAvailablePropertyId",
                "UIA_IsExpandCollapsePatternAvailablePropertyId",
                "UIA_IsScrollPatternAvailablePropertyId",
                "UIA_IsTextPatternAvailablePropertyId",
            ):
                pid = getattr(uia_mod, prop_name, None)
                if pid is not None:
                    try:
                        cr.AddProperty(pid)
                    except Exception:
                        pass
            return cr
        except Exception:
            return None

    def _show_overlay_target(self, hwnd: int) -> None:
        """Highlight exact DWM-visible window bounds and track live HWND closure/resizing."""
        vis_bounds = get_visible_window_bounds(hwnd)
        if vis_bounds is not None:
            self._overlay.show_target(vis_bounds, hwnd=hwnd)

    def health_check(self) -> dict:
        desktop_ok, desktop_msg = is_interactive_desktop()
        if desktop_ok:
            desktop_ok, desktop_msg = input_desktop_status()
        uia_ok = False
        uia_msg = ""
        try:
            client, _ = self._uia()
            root = client.GetRootElement()
            uia_ok = root is not None
            uia_msg = "UIAutomation COM ready"
        except Exception as exc:
            uia_msg = f"UIAutomation COM failed: {exc}"

        return {
            "ok": desktop_ok and uia_ok,
            "platform": "Windows",
            "interactive_desktop": desktop_ok,
            "desktop_detail": desktop_msg,
            "uia_ready": uia_ok,
            "uia_detail": uia_msg,
            "server_elevated": self._self_elevated,
            "displays": get_display_inventory(),
        }

    def desktop_ready(self) -> tuple[bool, str]:
        return input_desktop_status()

    def list_popups(self, window_id: str) -> list[dict]:
        win = self._inspect_hwnd(parse_hwnd(window_id), check_elevation=False)
        if win is None:
            return []
        return find_owned_popups(parse_hwnd(window_id), win.pid)

    def control_state(self) -> str:
        return self._overlay.control_state()

    def list_apps(self) -> list[AppInfo]:
        windows = enumerate_windows(include_minimized=True)
        grouped: dict[str, list[WindowInfo]] = defaultdict(list)
        for win in windows:
            grouped[win.app].append(win)

        apps: list[AppInfo] = []
        for app_name, wins in grouped.items():
            pids = sorted({w.pid for w in wins})
            titles = [w.title for w in wins[:5]]
            apps.append(
                AppInfo(
                    app=app_name,
                    pids=pids,
                    window_count=len(wins),
                    primary_window_id=wins[0].window_id,
                    titles=titles,
                )
            )
        return apps

    def list_windows(
        self,
        app: str | None = None,
        include_minimized: bool = False,
    ) -> list[WindowInfo]:
        return enumerate_windows(app_filter=app, include_minimized=include_minimized)

    def _inspect_hwnd(self, hwnd: int, check_elevation: bool = True) -> WindowInfo | None:
        """Inspect a specific HWND directly (supports titleless visible popups/dialogs)."""
        inspect_fn = getattr(win32_input, "inspect_window_by_hwnd", None)
        if inspect_fn is not None:
            try:
                return inspect_fn(hwnd, check_elevation=check_elevation)
            except Exception:
                pass
        if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
            return None
        if is_window_cloaked(hwnd):
            return None
        minimized = bool(win32gui.IsIconic(hwnd))
        try:
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        except Exception:
            return None
        width, height = right - left, bottom - top
        if not minimized and (width <= 1 or height <= 1):
            return None
        try:
            title = win32gui.GetWindowText(hwnd) or ""
        except Exception:
            title = ""
        try:
            cls = win32gui.GetClassName(hwnd) or ""
        except Exception:
            cls = ""
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return None
        try:
            app_name = psutil.Process(pid).name()
        except Exception:
            app_name = f"pid:{pid}"
        elev = is_pid_elevated(pid) if check_elevation else None
        fg_hwnd = win32gui.GetForegroundWindow()
        return WindowInfo(
            window_id=format_hwnd(hwnd),
            title=title,
            app=app_name,
            pid=pid,
            bounds=[left, top, width, height],
            is_foreground=(hwnd == fg_hwnd),
            is_minimized=minimized,
            is_elevated=elev,
            class_name=cls,
        )

    def _window_at_point(self, x: int, y: int) -> WindowInfo | None:
        """Resolve the top-level window underneath physical screen coordinate (x, y)."""
        try:
            hwnd_pt = _user32.WindowFromPoint(wt.POINT(int(x), int(y)))
            if not hwnd_pt:
                return None
            root_hwnd = _user32.GetAncestor(hwnd_pt, _GA_ROOT) or hwnd_pt
            win = self._inspect_hwnd(int(root_hwnd), check_elevation=True)
            if win is not None and win.class_name.lower().startswith(("systemoperatoroverlay", "systemoperatorbar")):
                return None
            return win
        except Exception:
            return None

    def resolve_window(
        self,
        app: str | None = None,
        window_id: str | None = None,
        check_elevation: bool = True,
    ) -> tuple[WindowInfo | None, list[str], str | None]:
        """Resolve a target window cleanly from window_id, app, or active foreground."""
        warnings: list[str] = []

        if window_id:
            try:
                target_hwnd = parse_hwnd(window_id)
            except ValueError:
                return None, warnings, f"Invalid window_id '{window_id}'."
            win = self._inspect_hwnd(target_hwnd, check_elevation=check_elevation)
            if win is not None:
                return win, warnings, None
            if win32gui.IsWindow(target_hwnd):
                return None, warnings, f"Window '{window_id}' exists but is hidden or unenumerable."
            return None, warnings, f"Window '{window_id}' no longer exists."

        all_windows = enumerate_windows(include_minimized=True, check_elevation=False)

        if app and app.strip():
            q = app.strip().lower()
            raw_matches = [
                (idx, w) for idx, w in enumerate(all_windows)
                if q in w.app.lower() or q in w.title.lower()
            ]
            if not raw_matches:
                return None, warnings, f"No visible window matching app='{app}'."

            def _rank(item: tuple[int, WindowInfo]) -> tuple[bool, int, bool, int]:
                idx, w = item
                app_l = w.app.lower()
                stem_l = Path(w.app).stem.lower()
                title_l = w.title.strip().lower()
                if q == app_l or q == stem_l:
                    tier = 0
                elif q in app_l:
                    tier = 1
                elif q == title_l:
                    tier = 2
                else:
                    tier = 3
                return (w.is_minimized, tier, not w.is_foreground, idx)

            ranked = [w for _, w in sorted(raw_matches, key=_rank)]
            chosen = ranked[0]
            if check_elevation and chosen.is_elevated is None:
                chosen = chosen.model_copy(update={"is_elevated": is_pid_elevated(chosen.pid)})
            if len(ranked) > 1:
                others = [f"{w.window_id}:{w.title[:40]}" for w in ranked[1:4]]
                warnings.append(
                    f"Matched {len(ranked)} windows for '{app}'; chose {chosen.window_id}. Others: {', '.join(others)}"
                )
            return chosen, warnings, None

        # Default to foreground window (including titleless popups)
        fg = [w for w in all_windows if w.is_foreground]
        chosen_fg: WindowInfo | None = fg[0] if fg else None
        if chosen_fg is None:
            fg_hwnd = win32gui.GetForegroundWindow()
            if fg_hwnd:
                chosen_fg = self._inspect_hwnd(fg_hwnd, check_elevation=check_elevation)
        if chosen_fg is None:
            non_min = [w for w in all_windows if not w.is_minimized]
            chosen_fg = non_min[0] if non_min else None
        if chosen_fg is not None:
            if check_elevation and chosen_fg.is_elevated is None:
                chosen_fg = chosen_fg.model_copy(update={"is_elevated": is_pid_elevated(chosen_fg.pid)})
            return chosen_fg, warnings, None
        return None, warnings, "No visible top-level windows found."

    def _extract_element_metadata(
        self,
        el: Any,
        uia_mod: Any,
        ref: str,
        index: int,
        cached: bool = False,
        query_lower: str | None = None,
        text_only: bool = False,
        exclude_offscreen: bool = False,
    ) -> ElementNode | None:
        try:
            if cached:
                ctrl_type = int(el.CachedControlType)
                name = (el.CachedName or "").strip()
                auto_id = (el.CachedAutomationId or "").strip() or None
                cls_name = (el.CachedClassName or "").strip()
                rect = el.CachedBoundingRectangle
                enabled = bool(el.CachedIsEnabled)
                focused = bool(el.CachedHasKeyboardFocus)
                offscreen = bool(el.CachedIsOffscreen)
                hwnd_raw = int(el.CachedNativeWindowHandle or 0)
            else:
                ctrl_type = int(el.CurrentControlType)
                name = (el.CurrentName or "").strip()
                auto_id = (el.CurrentAutomationId or "").strip() or None
                cls_name = (el.CurrentClassName or "").strip()
                rect = el.CurrentBoundingRectangle
                enabled = bool(el.CurrentIsEnabled)
                focused = bool(el.CurrentHasKeyboardFocus)
                offscreen = bool(el.CurrentIsOffscreen)
                hwnd_raw = int(el.CurrentNativeWindowHandle or 0)

            if exclude_offscreen and offscreen:
                return None

            role = CONTROL_TYPE_NAMES.get(ctrl_type, f"Control({ctrl_type})")
            w = max(0, int(rect.right - rect.left))
            h = max(0, int(rect.bottom - rect.top))
            bounds = [int(rect.left), int(rect.top), w, h]
            hwnd = hwnd_raw if hwnd_raw != 0 else None
        except Exception:
            return None

        def _cached_avail(prop_name: str) -> bool | None:
            if not cached:
                return None
            pid = getattr(uia_mod, prop_name, None)
            if pid is None:
                return None
            try:
                val = el.GetCachedPropertyValue(pid)
                if isinstance(val, (bool, int)):
                    return bool(val)
                return None
            except Exception:
                return None

        has_val = _cached_avail("UIA_IsValuePatternAvailablePropertyId")
        has_inv = _cached_avail("UIA_IsInvokePatternAvailablePropertyId")
        has_tog = _cached_avail("UIA_IsTogglePatternAvailablePropertyId")
        has_sel = _cached_avail("UIA_IsSelectionItemPatternAvailablePropertyId")
        has_exp = _cached_avail("UIA_IsExpandCollapsePatternAvailablePropertyId")
        has_scr = _cached_avail("UIA_IsScrollPatternAvailablePropertyId")
        has_txt = _cached_avail("UIA_IsTextPatternAvailablePropertyId")

        patterns: list[str] = []
        if has_val:
            patterns.append("value")
        if has_inv:
            patterns.append("invoke")
        if has_tog:
            patterns.append("toggle")
        if has_sel:
            patterns.append("select")
        if has_exp:
            patterns.append("expand")
        if has_scr:
            patterns.append("scroll")

        # Fast-reject filtered queries BEFORE cross-process RuntimeId/Value/Text COM calls
        if query_lower is not None:
            if text_only:
                pre_match = query_lower in name.lower()
                if not pre_match and has_val is False and not (has_txt and role in ("Edit", "Document")):
                    return None
            else:
                pre_match = (
                    query_lower in role.lower()
                    or query_lower in name.lower()
                    or query_lower in (auto_id or "").lower()
                )
                if (
                    not pre_match
                    and has_val is False
                    and has_tog is False
                    and not (has_txt and role in ("Edit", "Document"))
                ):
                    return None

        value: str | None = None
        text_value: str | None = None

        # Read cached ValueValue first, falling back to live ValuePattern only when needed
        if has_val is not False:
            got_cached_val = False
            if cached and has_val is True:
                val_pid = getattr(uia_mod, "UIA_ValueValuePropertyId", None)
                if val_pid is not None:
                    try:
                        raw_val = el.GetCachedPropertyValue(val_pid)
                        if isinstance(raw_val, str):
                            value = raw_val
                            text_value = raw_val
                            got_cached_val = True
                    except Exception:
                        pass
            if not got_cached_val:
                try:
                    vp = el.GetCurrentPattern(uia_mod.UIA_ValuePatternId)
                    if vp:
                        if "value" not in patterns:
                            patterns.append("value")
                        vp_iface = vp.QueryInterface(uia_mod.IUIAutomationValuePattern)
                        raw_val = vp_iface.CurrentValue
                        if raw_val is not None:
                            value = str(raw_val)
                            text_value = value
                except Exception:
                    pass

        if has_inv is None:
            try:
                if el.GetCurrentPattern(uia_mod.UIA_InvokePatternId):
                    patterns.append("invoke")
            except Exception:
                pass

        if has_tog is not False:
            got_cached_tog = False
            if cached and has_tog is True:
                tog_pid = getattr(uia_mod, "UIA_ToggleToggleStatePropertyId", None)
                if tog_pid is not None:
                    try:
                        raw_st = el.GetCachedPropertyValue(tog_pid)
                        if isinstance(raw_st, int) and not isinstance(raw_st, bool):
                            state_str = {0: "off", 1: "on", 2: "indeterminate"}.get(raw_st, str(raw_st))
                            if value is None:
                                value = f"toggle:{state_str}"
                            got_cached_tog = True
                    except Exception:
                        pass
            if not got_cached_tog:
                try:
                    tp = el.GetCurrentPattern(uia_mod.UIA_TogglePatternId)
                    if tp:
                        if "toggle" not in patterns:
                            patterns.append("toggle")
                        tp_iface = tp.QueryInterface(uia_mod.IUIAutomationTogglePattern)
                        state = int(tp_iface.CurrentToggleState)
                        state_str = {0: "off", 1: "on", 2: "indeterminate"}.get(state, str(state))
                        if value is None:
                            value = f"toggle:{state_str}"
                except Exception:
                    pass

        if has_sel is None:
            try:
                if el.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId):
                    patterns.append("select")
            except Exception:
                pass

        if has_exp is None:
            try:
                if el.GetCurrentPattern(uia_mod.UIA_ExpandCollapsePatternId):
                    patterns.append("expand")
            except Exception:
                pass

        if has_scr is None:
            try:
                if el.GetCurrentPattern(uia_mod.UIA_ScrollPatternId):
                    patterns.append("scroll")
            except Exception:
                pass

        if value is None and role in ("Edit", "Document") and (has_txt is not False):
            try:
                txp = el.GetCurrentPattern(uia_mod.UIA_TextPatternId)
                if txp:
                    patterns.append("text")
                    txp_iface = txp.QueryInterface(uia_mod.IUIAutomationTextPattern)
                    doc_range = txp_iface.DocumentRange
                    if doc_range:
                        txt = doc_range.GetText(300)
                        if txt:
                            value = str(txt)
                            text_value = value
            except Exception:
                pass

        has_substance = bool(name or auto_id or patterns or value or role in INTERACTIVE_ROLES)
        if not has_substance:
            return None
        if query_lower is not None:
            if text_only:
                text_hit = (
                    query_lower in name.lower()
                    or query_lower in (text_value or "").lower()
                    or (query_lower.startswith("toggle:") and query_lower in (value or "").lower())
                )
                if not text_hit:
                    return None
            elif not (
                query_lower in role.lower()
                or query_lower in name.lower()
                or query_lower in (auto_id or "").lower()
                or query_lower in (value or "").lower()
            ):
                return None

        if text_only:
            # No runtime ID or interaction metadata needed for wait predicates.
            return ElementNode(ref=ref, index=index, name=name, role=role, bounds=bounds, value=text_value or value)
        runtime_id: tuple[int, ...] | None = None
        if cached:
            rt_pid = getattr(uia_mod, "UIA_RuntimeIdPropertyId", None)
            if rt_pid is not None:
                try:
                    rt_cached = el.GetCachedPropertyValue(rt_pid)
                    if isinstance(rt_cached, (tuple, list)) and rt_cached:
                        runtime_id = tuple(int(x) for x in rt_cached)
                    elif rt_cached is None:
                        rt = el.GetRuntimeId()
                        runtime_id = tuple(int(x) for x in rt) if rt else None
                except Exception:
                    runtime_id = None
        else:
            try:
                rt = el.GetRuntimeId()
                runtime_id = tuple(int(x) for x in rt) if rt else None
            except Exception:
                runtime_id = None

        return ElementNode(
            ref=ref,
            index=index,
            role=role,
            name=name,
            value=value,
            automation_id=auto_id,
            class_name=cls_name,
            bounds=bounds,
            enabled=enabled,
            focused=focused,
            offscreen=offscreen,
            patterns=patterns,
            runtime_id=runtime_id,
            hwnd=hwnd,
        )

    def _matches_query(self, node: ElementNode, query_lower: str) -> bool:
        haystack = " ".join(
            [
                node.role,
                node.name,
                node.automation_id or "",
                node.value or "",
            ]
        ).lower()
        return query_lower in haystack

    @staticmethod
    def _get_children(
        walker: Any,
        element: Any,
        limit: int = 250,
        cache_req: Any | None = None,
    ) -> tuple[list[Any], bool, bool]:
        """Collect child UIA elements using CacheRequest; return (children, hit_limit, had_error)."""
        children: list[Any] = []
        try:
            child = (
                walker.GetFirstChildElementBuildCache(element, cache_req)
                if cache_req is not None
                else walker.GetFirstChildElement(element)
            )
        except Exception:
            return children, False, True
        had_error = False
        while child and len(children) < limit:
            children.append(child)
            try:
                child = (
                    walker.GetNextSiblingElementBuildCache(child, cache_req)
                    if cache_req is not None
                    else walker.GetNextSiblingElement(child)
                )
            except Exception:
                had_error = True
                child = None
                break
        return children, bool(child), had_error

    def _collect_uia_elements(
        self,
        hwnd: int,
        snapshot_id: str,
        query: str | None,
        max_elements: int,
        max_depth: int,
        timeout_sec: float = 2.5,
        text_only: bool = False,
        exclude_offscreen: bool = False,
    ) -> tuple[list[ElementNode], int, bool]:
        client, uia_mod = self._uia()
        cache_req = self._cache_req()
        try:
            root = client.ElementFromHandle(hwnd)
        except Exception:
            return [], 0, True
        if not root:
            return [], 0, True

        walker = client.ControlViewWalker
        deadline = time.monotonic() + timeout_sec
        query_lower = query.strip().lower() if query else None

        collected: list[ElementNode] = []
        matched_total = 0
        truncated = False
        # (element, depth, is_cached, inside_matched_section)
        bfs_queue: deque[tuple[Any, int, bool, bool]] = deque([(root, 0, False, False)])
        visited = 0
        max_visited = max(1800, max_elements * 15)
        # A query hit on a container (e.g. a "Export format" group) also returns its child
        # controls, so one filtered capture shows the section instead of just its label.
        expand_sections = query_lower is not None and not text_only

        while bfs_queue:
            if time.monotonic() > deadline or visited >= max_visited:
                truncated = True
                break
            curr, depth, is_cached, in_section = bfs_queue.popleft()
            visited += 1
            child_in_section = in_section

            if depth > 0:
                idx = len(collected)
                node = self._extract_element_metadata(
                    curr,
                    uia_mod,
                    f"{snapshot_id}:{idx}",
                    idx,
                    cached=is_cached,
                    query_lower=None if in_section else query_lower,
                    text_only=text_only,
                    exclude_offscreen=exclude_offscreen,
                )
                if node is not None:
                    matched_total += 1
                    collected.append(node)
                    if expand_sections:
                        child_in_section = True
                    if len(collected) >= max_elements:
                        if bfs_queue or depth < max_depth:
                            truncated = True
                        break

            if depth < max_depth:
                children, hit_limit, had_error = self._get_children(walker, curr, cache_req=cache_req)
                if hit_limit or had_error:
                    truncated = True
                child_cached = cache_req is not None
                for ch in children:
                    bfs_queue.append((ch, depth + 1, child_cached, child_in_section))

        return collected, matched_total, truncated

    def _match_live_candidate(
        self,
        curr: Any,
        target: ElementNode,
        uia_mod: Any,
        cached: bool = False,
    ) -> tuple[bool, Any | None, int]:
        """Return (is_exact_match, fallback_match, manhattan_distance) for a UIA element."""
        if target.runtime_id is not None:
            try:
                rt: Any = None
                if cached:
                    rt_pid = getattr(uia_mod, "UIA_RuntimeIdPropertyId", None)
                    if rt_pid is not None:
                        rt = curr.GetCachedPropertyValue(rt_pid)
                if not cached or rt is None:
                    rt = curr.GetRuntimeId()
                if isinstance(rt, (tuple, list)) and tuple(int(x) for x in rt) == target.runtime_id:
                    return True, curr, 0
            except Exception:
                pass
        try:
            ctrl_type = int(curr.CachedControlType if cached else curr.CurrentControlType)
            role = CONTROL_TYPE_NAMES.get(ctrl_type, f"Control({ctrl_type})")
            name = ((curr.CachedName if cached else curr.CurrentName) or "").strip()
            auto_id = ((curr.CachedAutomationId if cached else curr.CurrentAutomationId) or "").strip() or None
            if role == target.role and name == target.name and auto_id == target.automation_id:
                rect = curr.CachedBoundingRectangle if cached else curr.CurrentBoundingRectangle
                dx = abs(int(rect.left) - target.bounds[0])
                dy = abs(int(rect.top) - target.bounds[1])
                if dx <= 24 and dy <= 24:
                    return True, curr, dx + dy
                # Reject role-only fallback for unlabeled controls outside positional tolerance
                if not target.name and target.automation_id is None:
                    return False, None, 1_000_000_000
                return False, curr, dx + dy
        except Exception:
            pass
        return False, None, 1_000_000_000

    def _find_live_element(
        self,
        hwnd: int,
        target: ElementNode,
        timeout_sec: float = 1.8,
    ) -> Any | None:
        """Re-locate the live UIA element inside hwnd using ControlView FindAllBuildCache then BFS."""
        client, uia_mod = self._uia()
        try:
            root = client.ElementFromHandle(hwnd)
        except Exception:
            return None
        if not root:
            return None

        # Native controls often have their own HWND. Never trust a recycled handle.
        if target.hwnd and target.runtime_id is not None:
            try:
                child = target.hwnd
                if child != hwnd and win32gui.IsChild(hwnd, child):
                    candidate = client.ElementFromHandle(child)
                    if tuple(candidate.GetRuntimeId()) == target.runtime_id:
                        return candidate
            except Exception:
                pass  # Fall back to the normal window-scoped search.
        cache_req = self._cache_req()
        best_fallback: Any = None
        best_dist = 1_000_000_000

        def _search_cond(prop_cond: Any) -> tuple[Any | None, Any | None, int, bool]:
            try:
                ctrl_cond = client.ControlViewCondition
                cond = client.CreateAndCondition(ctrl_cond, prop_cond) if ctrl_cond is not None else prop_cond
            except Exception:
                cond = prop_cond
            found_arr = (
                root.FindAllBuildCache(uia_mod.TreeScope_Descendants, cond, cache_req)
                if cache_req is not None
                else root.FindAll(uia_mod.TreeScope_Descendants, cond)
            )
            arr_cached = cache_req is not None
            fb_local: Any = None
            fb_dist = 1_000_000_000
            if not found_arr or found_arr.Length <= 0:
                return None, None, fb_dist, False
            total_len = int(found_arr.Length)
            scan_len = min(total_len, 512)
            for i in range(scan_len):
                cand = found_arr.GetElement(i)
                exact, fb, dist = self._match_live_candidate(cand, target, uia_mod, cached=arr_cached)
                if exact:
                    return cand, cand, 0, False
                if fb is not None and dist < fb_dist:
                    fb_local = fb
                    fb_dist = dist
            return None, fb_local, fb_dist, total_len > scan_len

        # Fast native C++ UIA FindAllBuildCache in ControlView when AutomationId or Name is present
        try:
            prop_cond = None
            if target.automation_id:
                prop_cond = client.CreatePropertyCondition(uia_mod.UIA_AutomationIdPropertyId, target.automation_id)
            elif target.name and len(target.name) <= 120:
                prop_cond = client.CreatePropertyCondition(uia_mod.UIA_NamePropertyId, target.name)
            if prop_cond is not None:
                exact_el, fb_el, fb_d, overflow = _search_cond(prop_cond)
                if exact_el is not None:
                    return exact_el
                if fb_el is not None and fb_d < best_dist:
                    best_fallback = fb_el
                    best_dist = fb_d
                # Retry substring match for whitespace-padded HTML/CEF names if exact Name returned nothing
                if best_fallback is None and not target.automation_id and target.name and len(target.name) <= 120:
                    flags = getattr(uia_mod, "PropertyConditionFlags_MatchSubstring", 2)
                    sub_cond = client.CreatePropertyConditionEx(uia_mod.UIA_NamePropertyId, target.name, flags)
                    exact_el, fb_el, fb_d, overflow2 = _search_cond(sub_cond)
                    if exact_el is not None:
                        return exact_el
                    if fb_el is not None and fb_d < best_dist:
                        best_fallback = fb_el
                        best_dist = fb_d
                    overflow = overflow or overflow2
                if best_fallback is not None and not overflow:
                    return best_fallback
        except Exception:
            pass

        walker = client.ControlViewWalker
        deadline = time.monotonic() + timeout_sec
        bfs_queue: deque[tuple[Any, int, bool]] = deque([(root, 0, False)])
        visited = 0

        while bfs_queue and visited < 1800:
            if time.monotonic() > deadline:
                break
            curr, depth, is_cached = bfs_queue.popleft()
            visited += 1

            if depth > 0:
                exact, fb, dist = self._match_live_candidate(curr, target, uia_mod, cached=is_cached)
                if exact:
                    return curr
                if fb is not None and dist < best_dist:
                    best_fallback = fb
                    best_dist = dist

            if depth < 32:
                children, _, _ = self._get_children(walker, curr, cache_req=cache_req)
                child_cached = cache_req is not None
                for ch in children:
                    bfs_queue.append((ch, depth + 1, child_cached))

        return best_fallback

    def capture(
        self,
        store: SnapshotStore,
        app: str | None = None,
        window_id: str | None = None,
        mode: CaptureMode = "ax",
        query: str | None = None,
        max_elements: int = 120,
        max_depth: int = 18,
        since: str | None = None,
        region: list[int] | None = None,
        include_offscreen: bool = True,
        ocr: bool = False,
    ) -> CaptureResult:
        win, warnings, err = self.resolve_window(app=app, window_id=window_id)
        if win is None:
            return CaptureResult(ok=False, mode=mode, code="not_found", message=err or "Window not found.")

        try:
            self._safety.check_window_allowed(win.app, win.title)
        except SafetyViolation as exc:
            return CaptureResult(ok=False, mode=mode, window=win, code=exc.code, message=exc.message)

        hwnd = parse_hwnd(win.window_id)
        if win.is_minimized:
            warnings.append("Window is minimized; controls may appear offscreen and screenshots may be unavailable.")

        if win.is_elevated and not self._self_elevated:
            warnings.append(
                f"Target '{win.app}' is elevated (Admin). UIA inspection may succeed while UIPI blocks input."
            )

        elements: list[ElementNode] = []
        matched = 0
        truncated = False
        snapshot_id = store.next_snapshot_id()
        removed_refs: list[str] = []
        since_prev = False

        if mode in ("ax", "som"):
            # Minimized windows report every element offscreen, so never filter them.
            exclude_off = not include_offscreen and not win.is_minimized
            collect_kwargs = dict(
                hwnd=hwnd,
                snapshot_id=snapshot_id,
                query=query,
                max_elements=max(1, min(max_elements, 500)),
                max_depth=max(1, min(max_depth, 32)),
            )
            elements, matched, truncated = self._collect_uia_elements(**collect_kwargs, exclude_offscreen=exclude_off)
            if exclude_off and not elements:
                # Some toolkits flag everything offscreen; fall back to the unfiltered tree.
                elements, matched, truncated = self._collect_uia_elements(**collect_kwargs)
            if truncated:
                warnings.append(
                    "Element list truncated; pass query='...' to filter, or raise max_elements/max_depth."
                )

        image_b64: str | None = None
        capture_source: str | None = None
        img_size: list[int] | None = None
        capture_bounds: list[int] | None = None
        scale_factor: list[float] | None = None

        ocr_lines: list[str] = []
        image_format = "raw" if ocr and mode == "ax" else ("png" if ocr else "jpeg")  # OCR needs lossless pixels
        if (mode in ("som", "vision") or ocr) and not win.is_minimized:
            cap = capture_window_png(hwnd, region=region, image_format=image_format)
            if cap is not None:
                image_b64, img_size, capture_bounds, capture_source = cap
                sx = round(capture_bounds[2] / max(1, img_size[0]), 4)
                sy = round(capture_bounds[3] / max(1, img_size[1]), 4)
                scale_factor = [sx, sy]
                if capture_source == "screen_crop" and not win.is_foreground:
                    warnings.append(
                        "PrintWindow returned blank; fallback screen_crop captured screen bounds (may include overlapping windows)."
                    )
                if img_size[0] != capture_bounds[2]:
                    warnings.append(
                        f"Image scaled to {img_size[0]}x{img_size[1]} from bounds {capture_bounds[2]}x{capture_bounds[3]}; pass coordinate_space='image' with snapshot_id='{snapshot_id}' for exact auto-scaling."
                    )
                if ocr:
                    if isinstance(image_b64, Image.Image):
                        lines = read_text_lines(image_b64)
                        image_b64 = None
                    else:
                        lines = read_text_lines(Image.open(io.BytesIO(base64.b64decode(image_b64))))
                    if lines is None:
                        warnings.append("OCR unavailable (Windows OCR language pack or winrt packages missing).")
                    else:
                        ocr_lines = [
                            f"{ln['text']!r} @({ln['bounds'][0]},{ln['bounds'][1]},{ln['bounds'][2]},{ln['bounds'][3]})"
                            for ln in lines
                        ]
            else:
                warnings.append("Failed to capture window image.")

        prev_record: SnapshotRecord | None = store.save(
            snapshot_id=snapshot_id,
            window=win,
            elements=elements,
            capture_bounds=capture_bounds,
            image_size=img_size,
            update_element_latest=(mode in ("ax", "som")),
            since=since,
        )
        if mode in ("ax", "som") and since == "latest" and prev_record is not None:
            since_prev = True
            elements, removed_refs = diff_elements(prev_record.elements_list, elements)

        popups = find_owned_popups(hwnd, win.pid)
        if popups:
            popup_ids = ", ".join(f"{p['window_id']} ({p['title']})" for p in popups[:4])
            warnings.append(
                f"Detected {len(popups)} active popup/dialog surface(s) for this window/app: {popup_ids}. "
                "If expected controls are missing or main-window clicks do nothing, capture that popup window_id first."
            )

        return CaptureResult(
            ok=True,
            snapshot_id=snapshot_id,
            mode=mode,
            window=win,
            element_count=len(elements),
            total_matched=matched,
            truncated=truncated,
            since_previous=since_prev,
            elements=elements,
            removed_refs=removed_refs,
            popups=popups,
            image_base64=image_b64,
            image_mime_type="image/png" if image_format == "raw" else f"image/{image_format}",
            ocr_lines=ocr_lines,
            capture_source=capture_source,
            window_bounds=win.bounds,
            capture_bounds=capture_bounds,
            image_size=img_size,
            scale_factor=scale_factor,
            message=f"Captured '{win.title}' ({win.app}, {win.window_id}) in mode={mode}.",
            warnings=warnings,
        )

    def _check_uipi(self, win: WindowInfo, action: str) -> ActionResult | None:
        try:
            self._safety.check_window_allowed(win.app, win.title)
        except SafetyViolation as exc:
            return ActionResult(
                ok=False,
                action=action,
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )
        if win.is_elevated and not self._self_elevated:
            return ActionResult(
                ok=False,
                action=action,
                code="uipi_denied",
                effect="suspected_noop",
                message=(
                    f"Window '{win.title}' ({win.app}) runs at higher integrity (Admin) than this MCP server. "
                    "Windows UIPI blocks automated input into elevated windows."
                ),
            )
        return None

    def _read_element_state(
        self,
        live_el: Any,
        uia_mod: Any,
        include_text: bool = False,
    ) -> dict[str, Any]:
        state: dict[str, Any] = {}
        try:
            state["focused"] = bool(live_el.CurrentHasKeyboardFocus)
        except Exception:
            pass
        try:
            vp = live_el.GetCurrentPattern(uia_mod.UIA_ValuePatternId)
            if vp:
                state["value"] = str(vp.QueryInterface(uia_mod.IUIAutomationValuePattern).CurrentValue)
        except Exception:
            pass
        if include_text and "value" not in state:
            try:
                txp = live_el.GetCurrentPattern(uia_mod.UIA_TextPatternId)
                if txp:
                    doc = txp.QueryInterface(uia_mod.IUIAutomationTextPattern).DocumentRange
                    if doc:
                        txt = doc.GetText(300)
                        if txt is not None:
                            state["value"] = str(txt)
            except Exception:
                pass
        try:
            tp = live_el.GetCurrentPattern(uia_mod.UIA_TogglePatternId)
            if tp:
                state["toggle"] = int(tp.QueryInterface(uia_mod.IUIAutomationTogglePattern).CurrentToggleState)
        except Exception:
            pass
        try:
            sp = live_el.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId)
            if sp:
                state["selected"] = bool(sp.QueryInterface(uia_mod.IUIAutomationSelectionItemPattern).CurrentIsSelected)
        except Exception:
            pass
        try:
            ep = live_el.GetCurrentPattern(uia_mod.UIA_ExpandCollapsePatternId)
            if ep:
                state["expand"] = int(
                    ep.QueryInterface(uia_mod.IUIAutomationExpandCollapsePattern).CurrentExpandCollapseState
                )
        except Exception:
            pass
        return state

    def _element_center(self, el: ElementNode) -> tuple[int, int]:
        x, y, w, h = el.bounds
        return x + max(1, w) // 2, y + max(1, h) // 2

    def _live_element_center(self, live_el: Any | None, fallback_el: ElementNode) -> tuple[int, int]:
        """Read current live BoundingRectangle center, falling back to snapshot bounds if unavailable."""
        if live_el is not None:
            try:
                rect = live_el.CurrentBoundingRectangle
                w = int(rect.right) - int(rect.left)
                h = int(rect.bottom) - int(rect.top)
                if w > 0 and h > 0:
                    return int(rect.left) + w // 2, int(rect.top) + h // 2
            except Exception:
                pass
        return self._element_center(fallback_el)

    @staticmethod
    def _can_win32_set_text(target_el: ElementNode, top_hwnd: int) -> bool:
        """Allow WM_SETTEXT fallback only on dedicated child Edit/ComboBox/RichEdit HWNDs."""
        if not target_el.hwnd or target_el.hwnd == top_hwnd or not win32gui.IsWindow(target_el.hwnd):
            return False
        try:
            cls = (win32gui.GetClassName(target_el.hwnd) or "").lower()
        except Exception:
            cls = target_el.class_name.lower()
        return (
            target_el.role in ("Edit", "ComboBox")
            or "edit" in cls
            or "richedit" in cls
            or "msftedit" in cls
        )

    def _resolve_coordinate(
        self,
        store: SnapshotStore,
        coordinate: list[int],
        coordinate_space: CoordinateSpace,
        snapshot_id: str | None,
        window_id: str | None = None,
    ) -> tuple[int, int, WindowInfo | None]:
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
            raise SnapshotResolutionError("invalid_args", "coordinate must be [x, y].")
        if coordinate_space == "image":
            mapped, rec = store.map_image_coordinate(coordinate, snapshot_id=snapshot_id, window_id=window_id)
            return mapped[0], mapped[1], rec.window
        cx_raw, cy_raw = coordinate[0], coordinate[1]
        if isinstance(cx_raw, bool) or isinstance(cy_raw, bool):
            raise SnapshotResolutionError("invalid_args", "coordinate entries must be integers.")
        try:
            return int(cx_raw), int(cy_raw), None
        except (TypeError, ValueError) as exc:
            raise SnapshotResolutionError("invalid_args", "coordinate entries must be integers.") from exc

    def hover(
        self,
        store: SnapshotStore,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "foreground",
        bring_to_front: bool = True,
    ) -> ActionResult:
        if element is None and coordinate is None:
            return ActionResult(
                ok=False,
                action="hover",
                code="invalid_args",
                effect="suspected_noop",
                message="Provide either 'element' or 'coordinate' [x, y].",
            )

        target_win: WindowInfo | None = None
        target_el: ElementNode | None = None
        live_el: Any = None
        hx = hy = 0
        if element is not None:
            rec, target_el = store.resolve(element)
            target_win = rec.window
        else:
            assert coordinate is not None
            hx, hy, img_win = self._resolve_coordinate(
                store, coordinate, coordinate_space, snapshot_id, window_id=window_id
            )
            if window_id:
                target_win, _, err = self.resolve_window(window_id=window_id)
                if target_win is None:
                    return ActionResult(
                        ok=False,
                        action="hover",
                        delivery_mode=delivery_mode,
                        code="not_found",
                        effect="suspected_noop",
                        message=err or "Window not found.",
                    )
            else:
                target_win = img_win

        if target_win is None and delivery_mode == "foreground" and coordinate is not None:
            target_win = self._window_at_point(hx, hy)

        if target_win is not None:
            uipi_err = self._check_uipi(target_win, "hover")
            if uipi_err is not None:
                return uipi_err

        if target_el is not None and target_win is not None:
            hwnd = parse_hwnd(target_win.window_id)
            live_el = self._find_live_element(hwnd, target_el)
            if live_el is None:
                return ActionResult(
                    ok=False,
                    action="hover",
                    delivery_mode=delivery_mode,
                    code="stale",
                    effect="suspected_noop",
                    message=f"Element '{element}' is no longer present in live UI tree. Re-run capture().",
                )
            hx, hy = self._live_element_center(live_el, target_el)

        if delivery_mode == "background":
            if (
                target_el is not None
                and target_el.hwnd
                and win32gui.IsWindow(target_el.hwnd)
                and not win32gui.IsIconic(target_el.hwnd)
            ):
                if post_win32_hover(target_el.hwnd, hx, hy):
                    if target_win is not None:
                        self._show_overlay_target(parse_hwnd(target_win.window_id))
                    self._overlay.move_cursor(hx, hy, pulse=False)
                    return ActionResult(
                        ok=True,
                        action="hover",
                        delivery_mode="background",
                        effect="unverifiable",
                        message=f"Posted background WM_MOUSEMOVE to '{element}'. Re-capture to check hover state.",
                        details={"coordinate": [hx, hy]},
                    )
            return ActionResult(
                ok=False,
                action="hover",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message="Hover tooltips/menus on custom UIs require foreground pointer movement.",
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Call hover with delivery_mode='foreground' when the user is idle.",
                ),
            )

        if target_win is not None:
            focused_ok, prev_fg = focus_hwnd_foreground(parse_hwnd(target_win.window_id))
            if not focused_ok:
                return ActionResult(
                    ok=False,
                    action="hover",
                    delivery_mode="foreground",
                    code="focus_failed",
                    effect="suspected_noop",
                    message=f"Could not focus '{target_win.title}' for foreground hover.",
                )
            if target_el is not None and live_el is not None:
                hx, hy = self._live_element_center(live_el, target_el)
        else:
            prev_fg = None

        self._overlay.clear_bar_for_point(hx, hy)
        pt_win = self._window_at_point(hx, hy)
        if pt_win is not None:
            uipi_pt = self._check_uipi(pt_win, "hover")
            if uipi_pt is not None:
                if target_win is not None and not bring_to_front:
                    restore_foreground(prev_fg)
                return uipi_pt

        if target_win is not None:
            self._show_overlay_target(parse_hwnd(target_win.window_id))
        self._overlay.move_cursor(hx, hy, pulse=False)

        try:
            sent = send_mouse_move(hx, hy)
            time.sleep(0.08)
        finally:
            if target_win is not None and not bring_to_front and prev_fg and prev_fg != parse_hwnd(target_win.window_id):
                restore_foreground(prev_fg)

        return ActionResult(
            ok=sent,
            action="hover",
            delivery_mode="foreground",
            code=None if sent else "input_failed",
            effect="unverifiable" if sent else "suspected_noop",
            message=f"Moved pointer to ({hx},{hy})." if sent else "SendInput mouse move failed.",
            details={"coordinate": [hx, hy]},
        )

    def click(
        self,
        store: SnapshotStore,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        button: MouseButton = "left",
        clicks: int = 1,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
    ) -> ActionResult:
        if element is None and coordinate is None:
            return ActionResult(
                ok=False,
                action="click",
                code="invalid_args",
                effect="suspected_noop",
                message="Provide either 'element' (from capture) or 'coordinate' [x, y].",
            )

        target_win: WindowInfo | None = None
        target_el: ElementNode | None = None
        coord_xy: tuple[int, int] | None = None
        if element is not None:
            rec, target_el = store.resolve(element)
            target_win = rec.window
        else:
            assert coordinate is not None
            cx_map, cy_map, img_win = self._resolve_coordinate(
                store, coordinate, coordinate_space, snapshot_id, window_id=window_id
            )
            coord_xy = (cx_map, cy_map)
            if window_id:
                target_win, _, err = self.resolve_window(window_id=window_id)
                if target_win is None:
                    return ActionResult(
                        ok=False,
                        action="click",
                        delivery_mode=delivery_mode,
                        code="not_found",
                        effect="suspected_noop",
                        message=err or "Window not found.",
                    )
            else:
                target_win = img_win
                if target_win is None and delivery_mode == "foreground":
                    target_win = self._window_at_point(cx_map, cy_map)
                if target_win is None and delivery_mode == "background":
                    target_win, _, err = self.resolve_window(window_id=None)
                    if target_win is None:
                        return ActionResult(
                            ok=False,
                            action="click",
                            delivery_mode=delivery_mode,
                            code="not_found",
                            effect="suspected_noop",
                            message=err or "Window not found.",
                        )

        if target_win is not None:
            uipi_err = self._check_uipi(target_win, "click")
            if uipi_err is not None:
                return uipi_err

        # Element path
        if target_el is not None and target_win is not None:
            hwnd = parse_hwnd(target_win.window_id)
            live_el = self._find_live_element(hwnd, target_el)
            if live_el is None:
                return ActionResult(
                    ok=False,
                    action="click",
                    delivery_mode=delivery_mode,
                    code="stale",
                    effect="suspected_noop",
                    message=f"Element '{element}' is no longer present in live UI tree. Re-run capture().",
                )
            _, uia_mod = self._uia()
            before_state = self._read_element_state(live_el, uia_mod)
            cx, cy = self._live_element_center(live_el, target_el)

            if delivery_mode == "background":
                if button == "left" and clicks == 1:
                    self._show_overlay_target(hwnd)
                    self._overlay.move_cursor(cx, cy, pulse=True)
                    fg_before = win32gui.GetForegroundWindow()
                    # Prefer semantic UIA patterns in order, falling through on COMError
                    invoked_kind: str | None = None
                    pattern_order = [p for p in ("toggle", "select", "invoke", "expand") if p in target_el.patterns]
                    native_button = (
                        target_el.role in ("Button", "SplitButton")
                        and bool(target_el.hwnd)
                        and target_el.hwnd != hwnd
                        and "toggle" not in target_el.patterns
                        and "select" not in target_el.patterns
                        and win32gui.IsWindow(target_el.hwnd)
                    )
                    if native_button:
                        # Win32/WinForms buttons run their click handler inside a synchronous UIA Invoke.
                        # If it opens a modal dialog, Invoke blocks and the app answers no UIA requests
                        # until the dialog closes. A posted click (below) is asynchronous and safe.
                        pattern_order = []
                    for pat in pattern_order:
                        try:
                            if pat == "toggle":
                                tp = live_el.GetCurrentPattern(uia_mod.UIA_TogglePatternId).QueryInterface(
                                    uia_mod.IUIAutomationTogglePattern
                                )
                                tp.Toggle()
                                invoked_kind = "toggle"
                                break
                            if pat == "select":
                                sp = live_el.GetCurrentPattern(uia_mod.UIA_SelectionItemPatternId).QueryInterface(
                                    uia_mod.IUIAutomationSelectionItemPattern
                                )
                                sp.Select()
                                invoked_kind = "select"
                                break
                            if pat == "invoke":
                                ip = live_el.GetCurrentPattern(uia_mod.UIA_InvokePatternId).QueryInterface(
                                    uia_mod.IUIAutomationInvokePattern
                                )
                                ip.Invoke()
                                invoked_kind = "invoke"
                                break
                            if pat == "expand":
                                ep = live_el.GetCurrentPattern(uia_mod.UIA_ExpandCollapsePatternId).QueryInterface(
                                    uia_mod.IUIAutomationExpandCollapsePattern
                                )
                                cur = int(ep.CurrentExpandCollapseState)
                                if cur == 0:
                                    ep.Expand()
                                else:
                                    ep.Collapse()
                                invoked_kind = "expand"
                                break
                        except Exception as exc:
                            if _is_uia_timeout(exc):
                                # The call reached the app and is still running there (typically a modal
                                # dialog). Falling back would press the control a second time.
                                return ActionResult(
                                    ok=True,
                                    action="click",
                                    delivery_mode="background",
                                    effect="unverifiable",
                                    message=(
                                        f"UIA {pat} on '{element}' timed out: the app is busy, usually because it "
                                        "opened a modal dialog. Check capture popups; do not click again."
                                    ),
                                    details={"pattern": pat, "timed_out": True},
                                )
                            invoked_kind = None

                    if invoked_kind is not None:
                        time.sleep(0.04)
                        after_state = self._read_element_state(live_el, uia_mod)
                        # Some UWP apps (like Calculator) pull focus during UIA Invoke(); restore silently
                        if fg_before and win32gui.GetForegroundWindow() != fg_before:
                            restore_foreground(fg_before)
                        changed = (
                            (invoked_kind == "toggle" and after_state.get("toggle") != before_state.get("toggle"))
                            or (
                                invoked_kind == "select"
                                and before_state.get("selected") is not True
                                and after_state.get("selected") is True
                            )
                            or (invoked_kind == "expand" and after_state.get("expand") != before_state.get("expand"))
                        )
                        effect = "confirmed" if changed else "unverifiable"
                        return ActionResult(
                            ok=True,
                            action="click",
                            delivery_mode="background",
                            effect=effect,
                            verified=changed,
                            message=(
                                f"Background UIA {invoked_kind} on '{element}' ({target_el.role} {target_el.name!r})."
                            ),
                            details={"pattern": invoked_kind, "before": before_state, "after": after_state},
                        )

                    # Win32 child HWND background click fallback
                    if (
                        target_el.hwnd
                        and win32gui.IsWindow(target_el.hwnd)
                        and not win32gui.IsIconic(target_el.hwnd)
                        and not (target_el.hwnd == hwnd and target_el.role in ("Window", "TitleBar"))
                    ):
                        is_button = target_el.hwnd != hwnd and is_button_hwnd(target_el.hwnd)
                        if is_button and not win32gui.IsWindowEnabled(target_el.hwnd):
                            return ActionResult(
                                ok=False,
                                action="click",
                                delivery_mode="background",
                                code="disabled",
                                effect="suspected_noop",
                                message=f"'{element}' ({target_el.name!r}) is disabled; nothing was clicked.",
                            )
                        posted = (
                            post_button_click(target_el.hwnd)
                            if is_button
                            else post_win32_click(target_el.hwnd, cx, cy)
                        )
                        if posted:
                            if fg_before and win32gui.GetForegroundWindow() != fg_before:
                                restore_foreground(fg_before)
                            return ActionResult(
                                ok=True,
                                action="click",
                                delivery_mode="background",
                                effect="unverifiable",
                                message=f"Posted background Win32 click to child control '{element}'. Re-capture to confirm.",
                            )

                return ActionResult(
                    ok=False,
                    action="click",
                    delivery_mode="background",
                    code="background_unavailable",
                    effect="suspected_noop",
                    message=(
                        f"Element '{element}' ({target_el.role}) cannot accept background {button} click (clicks={clicks})."
                    ),
                    escalation=EscalationHint(
                        recommended="foreground",
                        reason="Retry the same click with delivery_mode='foreground' when visible focus change is acceptable.",
                    ),
                )

            # Foreground element click: focus/restore window BEFORE reading final live coordinates
            focused_ok, prev_fg = focus_hwnd_foreground(hwnd)
            if not focused_ok:
                return ActionResult(
                    ok=False,
                    action="click",
                    delivery_mode="foreground",
                    code="focus_failed",
                    effect="suspected_noop",
                    message=f"Could not bring window '{target_win.title}' to foreground for physical click.",
                )
            cx, cy = self._live_element_center(live_el, target_el)
            self._overlay.clear_bar_for_point(cx, cy)
            pt_win = self._window_at_point(cx, cy)
            if pt_win is not None:
                uipi_pt = self._check_uipi(pt_win, "click")
                if uipi_pt is not None:
                    if not bring_to_front and prev_fg and prev_fg != hwnd:
                        restore_foreground(prev_fg)
                    return uipi_pt
            self._show_overlay_target(hwnd)
            self._overlay.move_cursor(cx, cy, pulse=True)
            try:
                sent = send_mouse_click(cx, cy, button=button, clicks=clicks)
            finally:
                if not bring_to_front and prev_fg and prev_fg != hwnd:
                    time.sleep(0.05)
                    restore_foreground(prev_fg)
            return ActionResult(
                ok=sent,
                action="click",
                delivery_mode="foreground",
                code=None if sent else "input_failed",
                effect="unverifiable" if sent else "suspected_noop",
                message=(
                    f"Foreground {button} click (x{clicks}) sent at ({cx},{cy}) for '{element}'. Re-capture to verify."
                    if sent
                    else "SendInput mouse click failed."
                ),
                details={"coordinate": [cx, cy]},
            )

        # Coordinate click path
        assert coord_xy is not None
        x, y = coord_xy

        if delivery_mode == "background":
            return ActionResult(
                ok=False,
                action="click",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message="Raw coordinate clicks cannot verify targets safely in background mode.",
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Use an element handle in background mode, or escalate this coordinate click to delivery_mode='foreground'.",
                ),
            )

        prev_fg = None
        if target_win is not None:
            focused_ok, prev_fg = focus_hwnd_foreground(parse_hwnd(target_win.window_id))
            if not focused_ok:
                return ActionResult(
                    ok=False,
                    action="click",
                    delivery_mode="foreground",
                    code="focus_failed",
                    effect="suspected_noop",
                    message=f"Could not bring window '{target_win.title}' to foreground for physical coordinate click.",
                )
            self._show_overlay_target(parse_hwnd(target_win.window_id))

        self._overlay.clear_bar_for_point(x, y)
        pt_win = self._window_at_point(x, y)
        if pt_win is not None:
            uipi_pt = self._check_uipi(pt_win, "click")
            if uipi_pt is not None:
                if target_win is not None and not bring_to_front and prev_fg and prev_fg != parse_hwnd(target_win.window_id):
                    restore_foreground(prev_fg)
                return uipi_pt

        self._overlay.move_cursor(x, y, pulse=True)
        try:
            sent = send_mouse_click(x, y, button=button, clicks=clicks)
        finally:
            if target_win is not None and not bring_to_front and prev_fg and prev_fg != parse_hwnd(target_win.window_id):
                time.sleep(0.05)
                restore_foreground(prev_fg)

        return ActionResult(
            ok=sent,
            action="click",
            delivery_mode="foreground",
            code=None if sent else "input_failed",
            effect="unverifiable" if sent else "suspected_noop",
            message=f"Foreground {button} click (x{clicks}) sent at ({x},{y})." if sent else "SendInput mouse click failed.",
            details={"coordinate": [x, y]},
        )

    def set_value(
        self,
        store: SnapshotStore,
        element: str,
        value: str,
        delivery_mode: DeliveryMode = "background",
    ) -> ActionResult:
        return self._set_value(store, element, value, delivery_mode)

    def _set_value(self, store: SnapshotStore, element: str, value: str, delivery_mode: DeliveryMode,
                   live_el: Any = None) -> ActionResult:
        rec, target_el = store.resolve(element)
        win = rec.window
        uipi_err = self._check_uipi(win, "set_value")
        if uipi_err is not None:
            return uipi_err

        hwnd = parse_hwnd(win.window_id)
        if live_el is None:
            live_el = self._find_live_element(hwnd, target_el)
        if live_el is None:
            return ActionResult(
                ok=False,
                action="set_value",
                delivery_mode=delivery_mode,
                code="stale",
                effect="suspected_noop",
                message=f"Element '{element}' is no longer present in '{win.title}'. Re-run capture().",
            )

        _, uia_mod = self._uia()
        try:
            vp = live_el.GetCurrentPattern(uia_mod.UIA_ValuePatternId)
        except Exception:
            vp = None

        is_password = False
        try:
            is_password = bool(live_el.CurrentIsPassword)
        except Exception:
            pass

        if vp is not None:
            try:
                vp_iface = vp.QueryInterface(uia_mod.IUIAutomationValuePattern)
                if bool(vp_iface.CurrentIsReadOnly):
                    return ActionResult(
                        ok=False,
                        action="set_value",
                        delivery_mode=delivery_mode,
                        code="read_only",
                        effect="suspected_noop",
                        message=f"Element '{element}' is marked read-only.",
                    )
            except Exception:
                vp_iface = None
        else:
            vp_iface = None

        if delivery_mode == "foreground":
            fg_res = self.type_text(
                store,
                text=value,
                element=element,
                clear_first=True,
                press_enter=False,
                delivery_mode="foreground",
                bring_to_front=False,
            )
            fg_res.action = "set_value"
            return fg_res

        self._show_overlay_target(hwnd)
        cx, cy = self._live_element_center(live_el, target_el)
        self._overlay.move_cursor(cx, cy, pulse=True)

        if vp_iface is not None:
            try:
                vp_iface.SetValue(value)
                time.sleep(0.03)
                read_back = str(vp_iface.CurrentValue or "")
                matched = read_back == value
                if matched:
                    return ActionResult(
                        ok=True,
                        action="set_value",
                        delivery_mode="background",
                        effect="confirmed",
                        verified=True,
                        message=f"Set value on '{element}' and verified read-back match.",
                        details={"read_back": read_back},
                    )
                if is_password:
                    return ActionResult(
                        ok=True,
                        action="set_value",
                        delivery_mode="background",
                        effect="unverifiable",
                        verified=False,
                        message=f"SetValue completed on masked password element '{element}'.",
                    )
                return ActionResult(
                    ok=False,
                    action="set_value",
                    delivery_mode="background",
                    code="verification_failed",
                    effect="suspected_noop",
                    verified=False,
                    message=f"SetValue completed on '{element}', but read-back returned {read_back!r} instead of {value!r}.",
                    escalation=EscalationHint(
                        recommended="foreground",
                        reason="Use type_text with delivery_mode='foreground' and clear_first=True (Electron/React controlled inputs often revert ValuePattern.SetValue).",
                    ),
                    details={"read_back": read_back},
                )
            except Exception as exc:
                if self._can_win32_set_text(target_el, hwnd):
                    ok_w32, rb = send_win32_set_text(target_el.hwnd, value)
                    if ok_w32:
                        matched = rb == value
                        if matched:
                            return ActionResult(
                                ok=True,
                                action="set_value",
                                delivery_mode="background",
                                effect="confirmed",
                                verified=True,
                                message=f"Set value via Win32 WM_SETTEXT on '{element}'.",
                                details={"read_back": rb},
                            )
                        if is_password:
                            return ActionResult(
                                ok=True,
                                action="set_value",
                                delivery_mode="background",
                                effect="unverifiable",
                                verified=False,
                                message=f"Set masked value via Win32 WM_SETTEXT on '{element}'.",
                            )
                        return ActionResult(
                            ok=False,
                            action="set_value",
                            delivery_mode="background",
                            code="verification_failed",
                            effect="suspected_noop",
                            verified=False,
                            message=f"WM_SETTEXT completed on '{element}', but read-back returned {rb!r}.",
                            escalation=EscalationHint(
                                recommended="foreground",
                                reason="Use type_text with delivery_mode='foreground' and clear_first=True.",
                            ),
                            details={"read_back": rb},
                        )
                return ActionResult(
                    ok=False,
                    action="set_value",
                    delivery_mode=delivery_mode,
                    code="background_unavailable",
                    effect="suspected_noop",
                    message=f"ValuePattern.SetValue failed ({exc}).",
                    escalation=EscalationHint(
                        recommended="foreground",
                        reason="Use type_text with delivery_mode='foreground' and clear_first=True.",
                    ),
                )

        if self._can_win32_set_text(target_el, hwnd):
            ok_w32, rb = send_win32_set_text(target_el.hwnd, value)
            if ok_w32:
                matched = rb == value
                if matched:
                    return ActionResult(
                        ok=True,
                        action="set_value",
                        delivery_mode="background",
                        effect="confirmed",
                        verified=True,
                        message=f"Set value via Win32 WM_SETTEXT on '{element}'.",
                        details={"read_back": rb},
                    )
                if is_password:
                    return ActionResult(
                        ok=True,
                        action="set_value",
                        delivery_mode="background",
                        effect="unverifiable",
                        verified=False,
                        message=f"Set masked value via Win32 WM_SETTEXT on '{element}'.",
                    )
                return ActionResult(
                    ok=False,
                    action="set_value",
                    delivery_mode="background",
                    code="verification_failed",
                    effect="suspected_noop",
                    verified=False,
                    message=f"WM_SETTEXT completed on '{element}', but read-back returned {rb!r}.",
                    escalation=EscalationHint(
                        recommended="foreground",
                        reason="Use type_text with delivery_mode='foreground' and clear_first=True.",
                    ),
                    details={"read_back": rb},
                )

        return ActionResult(
            ok=False,
            action="set_value",
            delivery_mode=delivery_mode,
            code="background_unavailable",
            effect="suspected_noop",
            message=f"Element '{element}' ({target_el.role}) does not support UIA ValuePattern or Win32 Edit WM_SETTEXT.",
            escalation=EscalationHint(
                recommended="foreground",
                reason="Escalate to type_text(element=..., clear_first=True, delivery_mode='foreground').",
            ),
        )

    def type_text(
        self,
        store: SnapshotStore,
        text: str,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        clear_first: bool = False,
        press_enter: bool = False,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
    ) -> ActionResult:
        if delivery_mode == "background":
            if element is not None and not press_enter:
                rec, target_el = store.resolve(element)
                if "value" in target_el.patterns:
                    live_check = None
                    can_set = clear_first
                    if not can_set:
                        live_check = self._find_live_element(parse_hwnd(rec.window.window_id), target_el)
                        if live_check is None:
                            return ActionResult(
                                ok=False,
                                action="type_text",
                                delivery_mode="background",
                                code="stale",
                                effect="suspected_noop",
                                message=f"Element '{element}' vanished before typing. Re-run capture().",
                            )
                        _, uia_mod = self._uia()
                        live_val = self._read_element_state(live_check, uia_mod).get("value")
                        can_set = (live_val if live_val is not None else (target_el.value or "")) == ""
                    if can_set:
                        res = self._set_value(store, element, text, "background", live_check)
                        res.action = "type_text"
                        return res
            return ActionResult(
                ok=False,
                action="type_text",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message=(
                    "Background caret typing is unavailable for arbitrary focus/Enter sequences. "
                    "Use set_value() for empty/full replacement fields, or escalate to delivery_mode='foreground'."
                ),
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Retry type_text with delivery_mode='foreground' when the user is idle.",
                ),
            )

        # Foreground typing path
        target_win: WindowInfo | None = None
        target_el: ElementNode | None = None
        live_el: Any = None
        mapped_coord: tuple[int, int] | None = None
        if element is not None:
            rec, target_el = store.resolve(element)
            target_win = rec.window
        else:
            if coordinate is not None:
                mx, my, img_win = self._resolve_coordinate(
                    store, coordinate, coordinate_space, snapshot_id, window_id=window_id
                )
                mapped_coord = (mx, my)
            else:
                img_win = None
            if window_id:
                target_win, _, err = self.resolve_window(window_id=window_id)
            elif img_win is not None:
                target_win = img_win
                err = None
            elif mapped_coord is not None:
                target_win = self._window_at_point(mapped_coord[0], mapped_coord[1])
                err = None
                if target_win is None:
                    target_win, _, err = self.resolve_window(window_id=None)
            else:
                target_win, _, err = self.resolve_window(window_id=None)
            if target_win is None:
                return ActionResult(
                    ok=False,
                    action="type_text",
                    delivery_mode="foreground",
                    code="not_found",
                    effect="suspected_noop",
                    message=err or "Window not found.",
                )

        assert target_win is not None
        uipi_err = self._check_uipi(target_win, "type_text")
        if uipi_err is not None:
            return uipi_err

        hwnd = parse_hwnd(target_win.window_id)
        _, uia_mod = self._uia()
        before_val: str | None = None
        is_password = False

        if target_el is not None:
            live_el = self._find_live_element(hwnd, target_el)
            if live_el is None:
                return ActionResult(
                    ok=False,
                    action="type_text",
                    delivery_mode="foreground",
                    code="stale",
                    effect="suspected_noop",
                    message=f"Element '{element}' vanished before typing. Re-run capture().",
                )
            before_val = self._read_element_state(live_el, uia_mod, include_text=True).get("value")
            try:
                is_password = bool(live_el.CurrentIsPassword)
            except Exception:
                pass

        focused_ok, prev_fg = focus_hwnd_foreground(hwnd)
        if not focused_ok:
            return ActionResult(
                ok=False,
                action="type_text",
                delivery_mode="foreground",
                code="focus_failed",
                effect="suspected_noop",
                message=f"Could not focus '{target_win.title}' for foreground typing.",
            )

        click_xy: tuple[int, int] | None = mapped_coord
        if target_el is not None:
            click_xy = self._live_element_center(live_el, target_el)

        if click_xy is not None:
            self._overlay.clear_bar_for_point(click_xy[0], click_xy[1])
            pt_win = self._window_at_point(click_xy[0], click_xy[1])
            if pt_win is not None:
                uipi_pt = self._check_uipi(pt_win, "type_text")
                if uipi_pt is not None:
                    if not bring_to_front and prev_fg and prev_fg != hwnd:
                        restore_foreground(prev_fg)
                    return uipi_pt

        self._show_overlay_target(hwnd)
        if click_xy is not None:
            self._overlay.move_cursor(click_xy[0], click_xy[1], pulse=True)

        ok = False
        try:
            if target_el is not None and live_el is not None:
                focused_widget = False
                try:
                    live_el.SetFocus()
                    time.sleep(0.03)
                    focused_widget = bool(live_el.CurrentHasKeyboardFocus)
                except Exception:
                    focused_widget = False
                if not focused_widget and click_xy is not None:
                    send_mouse_click(click_xy[0], click_xy[1], button="left", clicks=1)
                    time.sleep(0.05)
            elif mapped_coord is not None:
                send_mouse_click(mapped_coord[0], mapped_coord[1], button="left", clicks=1)
                time.sleep(0.05)

            if clear_first:
                send_key_chord("ctrl+a")
                time.sleep(0.02)
                send_key_chord("backspace")
                time.sleep(0.02)

            pasted = paste_text(text) if len(text) >= PASTE_MIN_CHARS else None
            ok = pasted if pasted is not None else send_unicode_text(text)
            if ok and press_enter:
                time.sleep(0.02)
                ok, _ = send_key_chord("enter")
        finally:
            time.sleep(0.06 + min(0.1, len(text) * 0.001))
            after_val = (
                self._read_element_state(live_el, uia_mod, include_text=True).get("value")
                if live_el is not None
                else None
            )
            if not bring_to_front and prev_fg and prev_fg != hwnd:
                restore_foreground(prev_fg)

        if not ok:
            return ActionResult(
                ok=False,
                action="type_text",
                delivery_mode="foreground",
                code="input_failed",
                effect="suspected_noop",
                message="SendInput failed while typing text.",
            )

        # Read-back verification detects widgets that swallow synthetic keystrokes
        if live_el is not None and after_val is not None and not is_password:
            if text:
                norm_text = text.replace("\r\n", "\n")
                norm_after = after_val.replace("\r\n", "\n")
                if norm_text in norm_after:
                    return ActionResult(
                        ok=True,
                        action="type_text",
                        delivery_mode="foreground",
                        effect="confirmed",
                        verified=True,
                        message="Typed text in foreground and verified via element read-back.",
                        details={"after": after_val},
                    )
                if not press_enter and "\n" not in norm_text and after_val == before_val:
                    return ActionResult(
                        ok=False,
                        action="type_text",
                        delivery_mode="foreground",
                        code="input_failed",
                        effect="suspected_noop",
                        message=(
                            "Foreground typing completed, but element read-back remained unchanged (widget may ignore synthetic keystrokes)."
                        ),
                        escalation=EscalationHint(
                            recommended="native_io",
                            reason="Stop retrying GUI keystrokes on this widget; edit the backing file or use CLI/API instead.",
                        ),
                        details={"before": before_val, "after": after_val},
                    )
            elif clear_first and after_val == "":
                return ActionResult(
                    ok=True,
                    action="type_text",
                    delivery_mode="foreground",
                    effect="confirmed",
                    verified=True,
                    message="Cleared text in foreground and verified empty element read-back.",
                    details={"after": after_val},
                )

        return ActionResult(
            ok=True,
            action="type_text",
            delivery_mode="foreground",
            effect="unverifiable",
            message=f"Typed {len(text)} character(s) in foreground. Re-capture to verify outcome.",
        )

    def press_key(
        self,
        keys: str,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
    ) -> ActionResult:
        if delivery_mode == "background":
            return ActionResult(
                ok=False,
                action="press_key",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message=f"Key chord '{keys}' requires foreground window focus on Windows.",
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Retry press_key with delivery_mode='foreground' when the user is idle.",
                ),
            )

        target_win, _, err = self.resolve_window(window_id=window_id)
        if target_win is None:
            return ActionResult(
                ok=False,
                action="press_key",
                delivery_mode="foreground",
                code="not_found",
                effect="suspected_noop",
                message=err or "Window not found.",
            )

        assert target_win is not None
        uipi_err = self._check_uipi(target_win, "press_key")
        if uipi_err is not None:
            return uipi_err

        hwnd = parse_hwnd(target_win.window_id)
        self._show_overlay_target(hwnd)
        focused_ok, prev_fg = focus_hwnd_foreground(hwnd)
        if not focused_ok:
            return ActionResult(
                ok=False,
                action="press_key",
                delivery_mode="foreground",
                code="focus_failed",
                effect="suspected_noop",
                message=f"Could not focus '{target_win.title}' to send '{keys}'.",
            )
        try:
            ok, err_msg = send_key_chord(keys)
        finally:
            if not bring_to_front and prev_fg and prev_fg != hwnd:
                time.sleep(0.05)
                restore_foreground(prev_fg)

        return ActionResult(
            ok=ok,
            action="press_key",
            delivery_mode="foreground",
            effect="unverifiable" if ok else "suspected_noop",
            code=None if ok else "input_failed",
            message=f"Sent '{keys}' to '{target_win.title}'." if ok else (err_msg or "Key chord failed."),
        )

    def _uia_text_matches(self, hwnd: int, text: str, timeout_sec: float = 0.8) -> int:
        """Return 1 if visible UIA text matches text in hwnd, else 0."""
        els, _, _ = self._collect_uia_elements(
            hwnd=hwnd,
            snapshot_id="scroll_find",
            query=text,
            max_elements=1,
            max_depth=32,
            timeout_sec=timeout_sec,
            text_only=True,
            exclude_offscreen=True,
        )
        return len(els)

    def _scroll_wheel_until_text(
        self,
        hwnd: int,
        target_text: str,
        amount: int,
        direction: ScrollDirection,
        delivery_mode: DeliveryMode,
        step_fn: Callable[[], bool],
    ) -> ActionResult:
        """Scroll incrementally via mouse wheel messages/events until target_text appears or frames stall."""
        steps_budget = max(1, min(amount, 15))
        scrolls_done = 0
        found = False
        at_end = False
        prev_cap = capture_window_png(hwnd, max_width=640, image_format="raw")
        previous_frame = prev_cap[0] if prev_cap else None
        stalled = 0
        occluded_screen_crop = False

        for step_idx in range(1, steps_budget + 1):
            if not step_fn():
                break
            scrolls_done = step_idx
            time.sleep(0.18)
            if self._uia_text_matches(hwnd, target_text) > 0:
                found = True
                break
            cur_cap = capture_window_png(hwnd, max_width=640, image_format="raw")
            current_frame = cur_cap[0] if cur_cap else None
            cur_source = cur_cap[3] if cur_cap else None
            if delivery_mode == "background" and cur_source == "screen_crop" and win32gui.GetForegroundWindow() != hwnd:
                # Occluded screen_crop reflects the covering window, not hwnd's scroll progress
                occluded_screen_crop = True
                stalled = 0
            elif images_differ(previous_frame, current_frame) is False:
                stalled += 1
                if stalled >= 2:
                    at_end = True
                    break
            else:
                stalled = 0
            previous_frame = current_frame

        escalation = (
            EscalationHint(
                recommended="foreground",
                reason="PrintWindow returned blank and fell back to occluded screen_crop; retry scroll with delivery_mode='foreground' or raise_window=True.",
            )
            if (not found and occluded_screen_crop)
            else None
        )
        details: dict[str, Any] = {
            "found": found,
            "at_end": at_end,
            "scrolls_performed": scrolls_done,
        }
        if occluded_screen_crop:
            details["occluded_screen_crop"] = True

        return ActionResult(
            ok=scrolls_done > 0,
            action="scroll",
            delivery_mode=delivery_mode,
            effect="confirmed" if found else ("unverifiable" if scrolls_done > 0 else "suspected_noop"),
            verified=found,
            code=None if scrolls_done > 0 else "input_failed",
            message=(
                f"Found '{target_text}' after {scrolls_done} {delivery_mode} scroll step(s)."
                if found
                else (
                    f"Reached end of scrollable view after {scrolls_done} step(s) without finding '{target_text}'."
                    if at_end
                    else (
                        f"Scrolled {scrolls_done} {delivery_mode} step(s) {direction} without finding '{target_text}' yet."
                        if scrolls_done > 0
                        else f"Failed to send {delivery_mode} wheel scroll."
                    )
                )
            ),
            escalation=escalation,
            details=details,
        )

    @staticmethod
    def _is_scroll_at_end(
        direction: ScrollDirection,
        before_h: float,
        before_v: float,
        after_h: float,
        after_v: float,
    ) -> bool:
        """Determine whether UIA ScrollPattern reached a scroll boundary or stopped moving."""
        if direction in ("up", "down") and after_v >= 0.0:
            if direction == "down" and after_v >= 99.9:
                return True
            if direction == "up" and after_v <= 0.1:
                return True
            return after_v == before_v
        if direction in ("left", "right") and after_h >= 0.0:
            if direction == "right" and after_h >= 99.9:
                return True
            if direction == "left" and after_h <= 0.1:
                return True
            return after_h == before_h
        return False

    def scroll(
        self,
        store: SnapshotStore,
        direction: ScrollDirection = "down",
        amount: int = 3,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "background",
        until_text: str | None = None,
        bring_to_front: bool = False,
    ) -> ActionResult:
        target_win: WindowInfo | None = None
        target_el: ElementNode | None = None
        live_el: Any = None
        mapped_coord: tuple[int, int] | None = None
        if element is not None:
            rec, target_el = store.resolve(element)
            target_win = rec.window
        else:
            if coordinate is not None:
                mx, my, img_win = self._resolve_coordinate(
                    store, coordinate, coordinate_space, snapshot_id, window_id=window_id
                )
                mapped_coord = (mx, my)
            else:
                img_win = None
            if window_id:
                target_win, _, err = self.resolve_window(window_id=window_id)
            elif img_win is not None:
                target_win = img_win
                err = None
            elif mapped_coord is not None:
                target_win = self._window_at_point(mapped_coord[0], mapped_coord[1])
                err = None
                if target_win is None:
                    target_win, _, err = self.resolve_window(window_id=None)
            else:
                target_win, _, err = self.resolve_window(window_id=None)
            if target_win is None:
                return ActionResult(
                    ok=False,
                    action="scroll",
                    delivery_mode=delivery_mode,
                    code="not_found",
                    effect="suspected_noop",
                    message=err or "Window not found.",
                )

        assert target_win is not None
        uipi_err = self._check_uipi(target_win, "scroll")
        if uipi_err is not None:
            return uipi_err

        hwnd = parse_hwnd(target_win.window_id)
        _, uia_mod = self._uia()

        if target_el is not None:
            live_el = self._find_live_element(hwnd, target_el)
            if live_el is None:
                return ActionResult(
                    ok=False,
                    action="scroll",
                    delivery_mode=delivery_mode,
                    code="stale",
                    effect="suspected_noop",
                    message=f"Element '{element}' is no longer present in '{target_win.title}'. Re-run capture().",
                )

        target_text = until_text.strip() if until_text and until_text.strip() else None

        if target_text and self._uia_text_matches(hwnd, target_text) > 0:
            self._show_overlay_target(hwnd)
            return ActionResult(
                ok=True,
                action="scroll",
                delivery_mode=delivery_mode,
                effect="confirmed",
                verified=True,
                message=f"Target text '{target_text}' is already visible without scrolling.",
                details={"found": True, "at_end": False, "scrolls_performed": 0},
            )

        if delivery_mode == "background":
            if target_el is not None:
                self._show_overlay_target(hwnd)
                cx, cy = self._live_element_center(live_el, target_el)
                self._overlay.move_cursor(cx, cy, pulse=False)
                if live_el is not None and "scroll" in target_el.patterns:
                    try:
                        scp = live_el.GetCurrentPattern(uia_mod.UIA_ScrollPatternId).QueryInterface(
                            uia_mod.IUIAutomationScrollPattern
                        )
                        axis_scrollable = (
                            bool(scp.CurrentVerticallyScrollable)
                            if direction in ("up", "down")
                            else bool(scp.CurrentHorizontallyScrollable)
                        )
                        if axis_scrollable:
                            before_v = float(scp.CurrentVerticalScrollPercent)
                            before_h = float(scp.CurrentHorizontalScrollPercent)
                            no_amt = uia_mod.ScrollAmount_NoAmount
                            inc = uia_mod.ScrollAmount_SmallIncrement
                            dec = uia_mod.ScrollAmount_SmallDecrement
                            h_amt = inc if direction == "right" else (dec if direction == "left" else no_amt)
                            v_amt = inc if direction == "down" else (dec if direction == "up" else no_amt)

                            if target_text is None:
                                for _ in range(max(1, min(amount, 20))):
                                    scp.Scroll(h_amt, v_amt)
                                after_v = float(scp.CurrentVerticalScrollPercent)
                                after_h = float(scp.CurrentHorizontalScrollPercent)
                                moved = (after_v != before_v) or (after_h != before_h)
                                at_end = self._is_scroll_at_end(direction, before_h, before_v, after_h, after_v)
                                return ActionResult(
                                    ok=True,
                                    action="scroll",
                                    delivery_mode="background",
                                    effect="confirmed" if moved else "unverifiable",
                                    verified=moved,
                                    message=f"Background UIA scroll {direction} x{amount} on '{element}'.",
                                    details={
                                        "before": [before_h, before_v],
                                        "after": [after_h, after_v],
                                        "at_end": at_end,
                                    },
                                )

                            steps_budget = max(1, min(amount, 15))
                            scrolls_done = 0
                            prev_h, prev_v = before_h, before_v
                            stalled_pct = 0
                            for step_idx in range(1, steps_budget + 1):
                                for _ in range(2):
                                    scp.Scroll(h_amt, v_amt)
                                scrolls_done = step_idx
                                time.sleep(0.12)
                                cur_v = float(scp.CurrentVerticalScrollPercent)
                                cur_h = float(scp.CurrentHorizontalScrollPercent)
                                if self._uia_text_matches(hwnd, target_text) > 0:
                                    return ActionResult(
                                        ok=True,
                                        action="scroll",
                                        delivery_mode="background",
                                        effect="confirmed",
                                        verified=True,
                                        message=f"Found '{target_text}' after {scrolls_done} background UIA scroll step(s).",
                                        details={
                                            "found": True,
                                            "at_end": False,
                                            "scrolls_performed": scrolls_done,
                                            "before": [before_h, before_v],
                                            "after": [cur_h, cur_v],
                                        },
                                    )
                                cur_axis = cur_v if direction in ("up", "down") else cur_h
                                prev_axis = prev_v if direction in ("up", "down") else prev_h
                                hit_hard_limit = (
                                    (direction in ("down", "right") and cur_axis >= 99.9)
                                    or (direction in ("up", "left") and 0.0 <= cur_axis <= 0.1)
                                )
                                if cur_axis == prev_axis:
                                    stalled_pct += 1
                                else:
                                    stalled_pct = 0
                                if hit_hard_limit or stalled_pct >= 2:
                                    return ActionResult(
                                        ok=True,
                                        action="scroll",
                                        delivery_mode="background",
                                        effect="unverifiable",
                                        verified=False,
                                        message=(
                                            f"Reached scroll boundary after {scrolls_done} step(s) without finding '{target_text}'."
                                        ),
                                        details={
                                            "found": False,
                                            "at_end": True,
                                            "scrolls_performed": scrolls_done,
                                            "before": [before_h, before_v],
                                            "after": [cur_h, cur_v],
                                        },
                                    )
                                prev_h, prev_v = cur_h, cur_v

                            return ActionResult(
                                ok=True,
                                action="scroll",
                                delivery_mode="background",
                                effect="unverifiable",
                                verified=False,
                                message=(
                                    f"Scrolled {scrolls_done} step(s) {direction} without finding '{target_text}' yet."
                                ),
                                details={
                                    "found": False,
                                    "at_end": False,
                                    "scrolls_performed": scrolls_done,
                                    "before": [before_h, before_v],
                                    "after": [prev_h, prev_v],
                                },
                            )
                    except Exception:
                        pass

                wheel_hwnd: int | None = None
                if target_el.hwnd and win32gui.IsWindow(target_el.hwnd) and not win32gui.IsIconic(target_el.hwnd):
                    wheel_hwnd = target_el.hwnd
                elif (
                    target_el.role in ("Document", "Pane", "List", "Tree", "DataGrid", "Table", "Window")
                    and win32gui.IsWindow(hwnd)
                    and not win32gui.IsIconic(hwnd)
                ):
                    wheel_hwnd = hwnd

                if wheel_hwnd is not None:
                    if target_text is None:
                        if post_win32_scroll(wheel_hwnd, cx, cy, direction, amount):
                            return ActionResult(
                                ok=True,
                                action="scroll",
                                delivery_mode="background",
                                effect="unverifiable",
                                message=f"Posted background WM_MOUSEWHEEL {direction} x{amount} to '{element}'.",
                            )
                    else:
                        win32_res = self._scroll_wheel_until_text(
                            hwnd=hwnd,
                            target_text=target_text,
                            amount=amount,
                            direction=direction,
                            delivery_mode="background",
                            step_fn=lambda: post_win32_scroll(wheel_hwnd, cx, cy, direction, 3),
                        )
                        if win32_res.ok:
                            return win32_res
            elif win32gui.IsWindow(hwnd) and not win32gui.IsIconic(hwnd):
                if mapped_coord is not None:
                    sx_bg, sy_bg = mapped_coord
                else:
                    wx, wy, ww, wh = target_win.bounds
                    sx_bg, sy_bg = wx + ww // 2, wy + wh // 2
                self._show_overlay_target(hwnd)
                self._overlay.move_cursor(sx_bg, sy_bg, pulse=False)
                if target_text is None:
                    if post_win32_scroll(hwnd, sx_bg, sy_bg, direction, amount):
                        return ActionResult(
                            ok=True,
                            action="scroll",
                            delivery_mode="background",
                            effect="unverifiable",
                            message=f"Posted background WM_MOUSEWHEEL {direction} x{amount} to window '{target_win.window_id}'.",
                        )
                else:
                    win32_res = self._scroll_wheel_until_text(
                        hwnd=hwnd,
                        target_text=target_text,
                        amount=amount,
                        direction=direction,
                        delivery_mode="background",
                        step_fn=lambda: post_win32_scroll(hwnd, sx_bg, sy_bg, direction, 3),
                    )
                    if win32_res.ok:
                        return win32_res

            return ActionResult(
                ok=False,
                action="scroll",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message="Target lacks background UIA ScrollPattern or Win32 scroll HWND.",
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Retry scroll with delivery_mode='foreground'.",
                ),
            )

        # Foreground scroll: focus/restore window BEFORE resolving final coordinates
        focused_ok, prev_fg = focus_hwnd_foreground(hwnd)
        if not focused_ok:
            return ActionResult(
                ok=False,
                action="scroll",
                delivery_mode="foreground",
                code="focus_failed",
                effect="suspected_noop",
                message=f"Could not focus '{target_win.title}' for scroll.",
            )

        if mapped_coord is not None:
            sx, sy = mapped_coord
        elif target_el is not None:
            sx, sy = self._live_element_center(live_el, target_el)
        else:
            refreshed = self._inspect_hwnd(hwnd, check_elevation=False)
            wx, wy, ww, wh = refreshed.bounds if refreshed is not None else target_win.bounds
            sx, sy = wx + ww // 2, wy + wh // 2

        self._overlay.clear_bar_for_point(sx, sy)
        pt_win = self._window_at_point(sx, sy)
        if pt_win is not None:
            uipi_pt = self._check_uipi(pt_win, "scroll")
            if uipi_pt is not None:
                if not bring_to_front and prev_fg and prev_fg != hwnd:
                    restore_foreground(prev_fg)
                return uipi_pt

        self._show_overlay_target(hwnd)
        self._overlay.move_cursor(sx, sy, pulse=False)

        if target_text is None:
            try:
                sent = send_mouse_scroll(sx, sy, direction, amount)
            finally:
                if not bring_to_front and prev_fg and prev_fg != hwnd:
                    time.sleep(0.04)
                    restore_foreground(prev_fg)

            return ActionResult(
                ok=sent,
                action="scroll",
                delivery_mode="foreground",
                code=None if sent else "input_failed",
                effect="unverifiable" if sent else "suspected_noop",
                message=f"Foreground scroll {direction} x{amount} at ({sx},{sy})." if sent else "SendInput scroll failed.",
            )

        try:
            return self._scroll_wheel_until_text(
                hwnd=hwnd,
                target_text=target_text,
                amount=amount,
                direction=direction,
                delivery_mode="foreground",
                step_fn=lambda: send_mouse_scroll(sx, sy, direction, 3),
            )
        finally:
            if not bring_to_front and prev_fg and prev_fg != hwnd:
                time.sleep(0.04)
                restore_foreground(prev_fg)

    def drag(
        self,
        store: SnapshotStore,
        from_element: str | None = None,
        to_element: str | None = None,
        from_coordinate: list[int] | None = None,
        to_coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "foreground",
        bring_to_front: bool = False,
    ) -> ActionResult:
        if delivery_mode == "background":
            return ActionResult(
                ok=False,
                action="drag",
                delivery_mode="background",
                code="background_unavailable",
                effect="suspected_noop",
                message="Drag-and-drop requires physical pointer movement on Windows.",
                escalation=EscalationHint(
                    recommended="foreground",
                    reason="Call drag with delivery_mode='foreground' when the user is idle.",
                ),
            )

        src_win: WindowInfo | None = None
        dst_win: WindowInfo | None = None
        el_a: ElementNode | None = None
        el_b: ElementNode | None = None
        live_a: Any = None
        live_b: Any = None

        if from_element:
            rec_a, el_a = store.resolve(from_element)
            x1, y1 = self._element_center(el_a)
            src_win = rec_a.window
        elif from_coordinate is not None:
            x1, y1, img_win_a = self._resolve_coordinate(
                store, from_coordinate, coordinate_space, snapshot_id, window_id=window_id
            )
            src_win = img_win_a
        else:
            return ActionResult(
                ok=False,
                action="drag",
                delivery_mode="foreground",
                code="invalid_args",
                effect="suspected_noop",
                message="Missing drag source.",
            )

        if to_element:
            rec_b, el_b = store.resolve(to_element)
            x2, y2 = self._element_center(el_b)
            dst_win = rec_b.window
        elif to_coordinate is not None:
            x2, y2, img_win_b = self._resolve_coordinate(
                store, to_coordinate, coordinate_space, snapshot_id, window_id=window_id
            )
            dst_win = img_win_b
        else:
            return ActionResult(
                ok=False,
                action="drag",
                delivery_mode="foreground",
                code="invalid_args",
                effect="suspected_noop",
                message="Missing drag destination.",
            )

        explicit_win: WindowInfo | None = None
        if window_id:
            explicit_win, _, err = self.resolve_window(window_id=window_id)
            if explicit_win is None:
                return ActionResult(
                    ok=False,
                    action="drag",
                    delivery_mode="foreground",
                    code="not_found",
                    effect="suspected_noop",
                    message=err or "Window not found.",
                )

        target_win = explicit_win or src_win or dst_win
        if target_win is None:
            target_win = self._window_at_point(x1, y1) or self._window_at_point(x2, y2)
        if target_win is None:
            target_win, _, _ = self.resolve_window(window_id=None)

        for candidate_win in (src_win, dst_win, target_win):
            if candidate_win is not None:
                uipi_err = self._check_uipi(candidate_win, "drag")
                if uipi_err is not None:
                    return uipi_err

        if el_a is not None and src_win is not None:
            live_a = self._find_live_element(parse_hwnd(src_win.window_id), el_a)
            if live_a is None:
                return ActionResult(
                    ok=False,
                    action="drag",
                    delivery_mode="foreground",
                    code="stale",
                    effect="suspected_noop",
                    message=f"Source element '{from_element}' is no longer present. Re-run capture().",
                )
        if el_b is not None and dst_win is not None:
            live_b = self._find_live_element(parse_hwnd(dst_win.window_id), el_b)
            if live_b is None:
                return ActionResult(
                    ok=False,
                    action="drag",
                    delivery_mode="foreground",
                    code="stale",
                    effect="suspected_noop",
                    message=f"Destination element '{to_element}' is no longer present. Re-run capture().",
                )

        prev_fg = None
        if target_win is not None:
            focused_ok, prev_fg = focus_hwnd_foreground(parse_hwnd(target_win.window_id))
            if not focused_ok:
                return ActionResult(
                    ok=False,
                    action="drag",
                    delivery_mode="foreground",
                    code="focus_failed",
                    effect="suspected_noop",
                    message=f"Could not bring '{target_win.title}' to foreground for drag.",
                )

        if el_a is not None and live_a is not None:
            x1, y1 = self._live_element_center(live_a, el_a)
        if el_b is not None and live_b is not None:
            x2, y2 = self._live_element_center(live_b, el_b)

        for pt_x, pt_y in ((x1, y1), (x2, y2)):
            self._overlay.clear_bar_for_point(pt_x, pt_y)
            pt_win = self._window_at_point(pt_x, pt_y)
            if pt_win is not None:
                uipi_pt = self._check_uipi(pt_win, "drag")
                if uipi_pt is not None:
                    if target_win is not None and not bring_to_front and prev_fg and prev_fg != parse_hwnd(target_win.window_id):
                        restore_foreground(prev_fg)
                    return uipi_pt

        if target_win is not None:
            self._show_overlay_target(parse_hwnd(target_win.window_id))
        self._overlay.move_cursor(x1, y1, pulse=True)
        try:
            ok = send_mouse_drag(x1, y1, x2, y2)
            if ok:
                self._overlay.move_cursor(x2, y2, pulse=True)
        finally:
            if target_win is not None and not bring_to_front and prev_fg and prev_fg != parse_hwnd(target_win.window_id):
                time.sleep(0.05)
                restore_foreground(prev_fg)

        return ActionResult(
            ok=ok,
            action="drag",
            delivery_mode="foreground",
            code=None if ok else "input_failed",
            effect="unverifiable" if ok else "suspected_noop",
            message=(
                f"Dragged ({x1},{y1}) -> ({x2},{y2}). Re-capture to confirm."
                if ok
                else "SendInput drag failed."
            ),
        )

    def focus_window(
        self,
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> ActionResult:
        win, warnings, err = self.resolve_window(app=app, window_id=window_id)
        if win is None:
            return ActionResult(
                ok=False,
                action="focus_window",
                code="not_found",
                effect="suspected_noop",
                message=err or "Window not found.",
            )

        try:
            self._safety.check_window_allowed(win.app, win.title)
        except SafetyViolation as exc:
            return ActionResult(
                ok=False,
                action="focus_window",
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )

        if not raise_window:
            return ActionResult(
                ok=True,
                action="focus_window",
                effect="confirmed",
                verified=True,
                message=(
                    f"Resolved target window '{win.title}' ({win.window_id}) without raising it. "
                    "Pass window_id directly to capture/input tools."
                ),
                details={"window": win.model_dump(), "warnings": warnings},
            )

        hwnd = parse_hwnd(win.window_id)
        ok, _ = focus_hwnd_foreground(hwnd)
        return ActionResult(
            ok=ok,
            action="focus_window",
            delivery_mode="foreground",
            code=None if ok else "focus_failed",
            effect="confirmed" if ok else "suspected_noop",
            verified=ok,
            message=f"Raised window '{win.title}' ({win.window_id})." if ok else "Could not raise window.",
            details={"window": win.model_dump(), "warnings": warnings},
        )

    @staticmethod
    def _match_launch_candidate(
        windows: list[WindowInfo],
        prog_stem: str,
        hint_lower: str,
    ) -> WindowInfo | None:
        """Select an existing window for launch_app without letting unrelated browser/IDE titles hijack."""
        scored: list[tuple[tuple[bool, int, bool, int], WindowInfo]] = []
        for idx, w in enumerate(windows):
            app_l = w.app.lower()
            stem_l = Path(w.app).stem.lower()
            title_l = w.title.lower()
            is_uwp_host = app_l == "applicationframehost.exe"
            tier: int | None = None
            if prog_stem and stem_l == prog_stem:
                tier = 0
            elif prog_stem and prog_stem in app_l:
                tier = 1
            elif hint_lower and (stem_l == hint_lower or hint_lower in app_l):
                tier = 2
            elif is_uwp_host and ((hint_lower and hint_lower in title_l) or (prog_stem and prog_stem in title_l)):
                tier = 3
            if tier is not None:
                scored.append(((w.is_minimized, tier, not w.is_foreground, idx), w))
        if not scored:
            return None
        scored.sort(key=lambda pair: pair[0])
        return scored[0][1]

    def launch_app(
        self,
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
    ) -> ActionResult:
        raw_prog = program.strip().strip('"')
        hint_lower = (app_hint or "").strip().lower()
        is_uri = "://" in raw_prog or (":" in raw_prog and not (len(raw_prog) >= 2 and raw_prog[1] == ":"))
        is_lnk = raw_prog.lower().endswith(".lnk")
        prog_stem = raw_prog.lower() if is_uri else Path(raw_prog).stem.lower()

        try:
            self._safety.check_window_allowed(raw_prog, app_hint or prog_stem)
        except SafetyViolation as exc:
            return ActionResult(
                ok=False,
                action="launch_app",
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )

        prev_fg = win32gui.GetForegroundWindow()

        # Fast-path: if app is already open and no CLI args were passed, reuse matching process/UWP window
        if not args and not is_uri:
            current_wins = enumerate_windows(include_minimized=True, check_elevation=False)
            existing = self._match_launch_candidate(current_wins, prog_stem, hint_lower)
            if existing is not None:
                try:
                    self._safety.check_window_allowed(existing.app, existing.title)
                except SafetyViolation as exc:
                    return ActionResult(
                        ok=False,
                        action="launch_app",
                        code=exc.code,
                        effect="suspected_noop",
                        message=exc.message,
                    )
                ex_hwnd = parse_hwnd(existing.window_id)
                if not keep_background:
                    focus_hwnd_foreground(ex_hwnd)
                elif existing.is_minimized:
                    win32gui.ShowWindow(ex_hwnd, win32con.SW_SHOWNOACTIVATE)
                    if prev_fg and win32gui.GetForegroundWindow() != prev_fg:
                        restore_foreground(prev_fg)
                refreshed = self._inspect_hwnd(ex_hwnd, check_elevation=True)
                if refreshed is not None:
                    existing = refreshed
                self._show_overlay_target(ex_hwnd)
                return ActionResult(
                    ok=True,
                    action="launch_app",
                    effect="confirmed",
                    verified=True,
                    message=f"Using already-open window {existing.window_id} ({existing.title!r}).",
                    details={"pid": existing.pid, "reused": True, "window": existing.model_dump()},
                )

        before_ids = {w.window_id for w in enumerate_windows(include_minimized=True, check_elevation=False)}
        proc: subprocess.Popen[Any] | None = None
        if not args and (is_uri or is_lnk):
            try:
                os.startfile(raw_prog)  # type: ignore[attr-defined]
            except Exception as exc:
                return ActionResult(
                    ok=False,
                    action="launch_app",
                    code="launch_failed",
                    effect="suspected_noop",
                    message=f"Failed to launch '{program}': {exc}",
                )
        else:
            cmd = shutil.which(raw_prog) or raw_prog
            try:
                proc = subprocess.Popen([cmd, *(args or [])], shell=False)
            except Exception as exc:
                return ActionResult(
                    ok=False,
                    action="launch_app",
                    code="launch_failed",
                    effect="suspected_noop",
                    message=f"Failed to launch '{program}': {exc}",
                )

        # Wait for spawned window (including UWP stubs / multi-process CEF/Steam launchers)
        deadline = time.monotonic() + max(0.3, min(wait_ms, 15000) / 1000.0)
        spawned_win: WindowInfo | None = None
        handoff_deadline: float | None = None

        while time.monotonic() < deadline:
            cur_windows = enumerate_windows(include_minimized=True, check_elevation=False)
            for w in cur_windows:
                if proc is not None and w.pid == proc.pid:
                    spawned_win = w
                    break
                if w.window_id not in before_ids:
                    w_app_l = w.app.lower()
                    w_title_l = w.title.lower()
                    if hint_lower and (hint_lower in w_title_l or hint_lower in w_app_l):
                        spawned_win = w
                        break
                    if prog_stem and (prog_stem in w_app_l or prog_stem in w_title_l):
                        spawned_win = w
                        break
            if spawned_win is not None:
                break
            if proc is not None:
                rc = proc.poll()
                if rc is not None:
                    if rc != 0:
                        return ActionResult(
                            ok=False,
                            action="launch_app",
                            code="launch_failed",
                            effect="suspected_noop",
                            message=f"Process '{program}' exited with code {rc} before opening a window.",
                            details={"pid": proc.pid, "returncode": rc},
                        )
                    # Exit code 0 can indicate a single-instance launcher handoff; allow brief settle
                    if handoff_deadline is None:
                        handoff_deadline = min(deadline, time.monotonic() + 0.6)
                    elif time.monotonic() >= handoff_deadline:
                        break
            time.sleep(0.08)

        if spawned_win is None and not is_uri:
            # Fallback for single-instance apps that focused an existing window instead of opening a new HWND
            cur_windows = enumerate_windows(include_minimized=True, check_elevation=False)
            spawned_win = self._match_launch_candidate(cur_windows, prog_stem, hint_lower)

        if spawned_win is not None:
            try:
                self._safety.check_window_allowed(spawned_win.app, spawned_win.title)
            except SafetyViolation as exc:
                return ActionResult(
                    ok=False,
                    action="launch_app",
                    code=exc.code,
                    effect="suspected_noop",
                    message=exc.message,
                )
            sp_hwnd = parse_hwnd(spawned_win.window_id)
            if not keep_background:
                focus_hwnd_foreground(sp_hwnd)
            else:
                if spawned_win.is_minimized:
                    win32gui.ShowWindow(sp_hwnd, win32con.SW_SHOWNOACTIVATE)
                if prev_fg and win32gui.GetForegroundWindow() != prev_fg:
                    restore_foreground(prev_fg)
                    time.sleep(0.05)
                    if win32gui.GetForegroundWindow() != prev_fg:
                        restore_foreground(prev_fg)
            refreshed = self._inspect_hwnd(sp_hwnd, check_elevation=True)
            if refreshed is not None:
                spawned_win = refreshed
            self._show_overlay_target(sp_hwnd)

        pid_val = proc.pid if proc is not None else (spawned_win.pid if spawned_win is not None else None)
        return ActionResult(
            ok=True,
            action="launch_app",
            effect="confirmed" if spawned_win else "unverifiable",
            verified=spawned_win is not None,
            message=(
                f"Launched '{program}'"
                + (f" (pid={pid_val})" if pid_val is not None else "")
                + (f" -> window {spawned_win.window_id} ({spawned_win.title!r})." if spawned_win else "; no window visible yet.")
            ),
            details={"pid": pid_val, "window": spawned_win.model_dump() if spawned_win else None},
        )

    def wait_for(
        self,
        store: SnapshotStore,
        window_id: str | None = None,
        app: str | None = None,
        text: str | None = None,
        text_gone: str | None = None,
        visual_change: bool = False,
        timeout_ms: int = 5000,
        poll_interval_ms: int = 500,
        abort_on: str | None = None,
    ) -> ActionResult:
        abort_labels = [lbl.strip() for lbl in (abort_on or "").split(",") if lbl.strip()]
        if app and app.strip():
            try:
                self._safety.check_window_allowed(app, app)
            except SafetyViolation as exc:
                return ActionResult(
                    ok=False,
                    action="wait_for",
                    code=exc.code,
                    effect="suspected_noop",
                    message=exc.message,
                )

        deadline = time.monotonic() + max(0.2, min(timeout_ms, 300000) / 1000.0)
        interval_sec = max(0.15, min(poll_interval_ms, 5000) / 1000.0)
        q_lower = text.strip().lower() if text and text.strip() else None
        gone_lower = text_gone.strip().lower() if text_gone and text_gone.strip() else None
        baseline_frame = None
        visual_ok = False
        last_capture_source: str | None = None

        if visual_change:
            win0, _, _ = self.resolve_window(app=app, window_id=window_id, check_elevation=False)
            if win0 is not None and not win0.is_minimized:
                try:
                    self._safety.check_window_allowed(win0.app, win0.title)
                except SafetyViolation as exc:
                    return ActionResult(ok=False, action="wait_for", code=exc.code, message=exc.message,
                                        effect="suspected_noop")
                cap0 = capture_window_png(parse_hwnd(win0.window_id), max_width=640, image_format="raw")
                if cap0 is not None:
                    baseline_frame = cap0[0]
                    last_capture_source = cap0[3]

        while time.monotonic() < deadline:
            win, _, _ = self.resolve_window(app=app, window_id=window_id, check_elevation=False)
            if win is not None:
                try:
                    self._safety.check_window_allowed(win.app, win.title)
                except SafetyViolation as exc:
                    return ActionResult(
                        ok=False,
                        action="wait_for",
                        code=exc.code,
                        effect="suspected_noop",
                        message=exc.message,
                    )

                if q_lower is None and gone_lower is None and not visual_change and not abort_labels:
                    return ActionResult(
                        ok=True,
                        action="wait_for",
                        effect="confirmed",
                        verified=True,
                        message=f"Window matched: '{win.title}' ({win.window_id}).",
                        details={"window": win.model_dump()},
                    )

                hwnd = parse_hwnd(win.window_id)

                # Share one bounded text scan across all predicates in this poll.
                title = win.title.lower()
                need_text = q_lower is not None and q_lower not in title
                need_gone = gone_lower is not None and gone_lower not in title
                labels = [label.lower() for label in abort_labels]
                if need_text:
                    labels.append(q_lower)
                if need_gone:
                    labels.append(gone_lower)
                hits: set[str] = set()
                truncated = False
                if labels:
                    single = len(labels) == 1
                    nodes, _, truncated = self._collect_uia_elements(
                        hwnd=hwnd, snapshot_id="wait", query=labels[0] if single else None,
                        max_elements=1 if single else 1800, max_depth=32,
                        timeout_sec=min(1.0, max(0, deadline - time.monotonic())),
                        text_only=True, exclude_offscreen=True,
                    )
                    for node in nodes:
                        for label in labels:
                            if single or label in node.name.lower() or label in (node.value or "").lower():
                                hits.add(label)
                for label in abort_labels:
                    if label.lower() in hits or label.lower() in title:
                        return ActionResult(
                            ok=False,
                            action="wait_for",
                            code="aborted",
                            effect="confirmed",
                            verified=True,
                            message=f"Failure label '{label}' appeared in '{win.title}'.",
                            details={"window": win.model_dump(), "abort_label": label},
                        )

                if visual_change and not visual_ok:
                    if not win.is_minimized:
                        cap_now = capture_window_png(hwnd, max_width=640, image_format="raw")
                        if cap_now is not None:
                            current_frame = cap_now[0]
                            last_capture_source = cap_now[3]
                            if baseline_frame is None:
                                baseline_frame = current_frame
                            elif images_differ(baseline_frame, current_frame) is True:
                                visual_ok = True

                gone_ok = gone_lower is None or (need_gone and not truncated and gone_lower not in hits)
                text_ok = not need_text or q_lower in hits
                # abort_on is best-effort on partial scans (containers over the child cap); blocking
                # success there would make text + abort_on time out on any long list.
                matched_count = int(bool(q_lower and text_ok))

                if (not visual_change or visual_ok) and gone_ok and text_ok:
                    details: dict[str, Any] = {"window": win.model_dump()}
                    if visual_change:
                        details["visual_changed"] = True
                        if last_capture_source is not None:
                            details["capture_source"] = last_capture_source
                        if last_capture_source == "screen_crop" and not win.is_foreground:
                            details["warning"] = (
                                "visual_change relied on screen_crop while window was not foreground."
                            )
                    if q_lower is not None:
                        details["matched_count"] = matched_count
                    parts: list[str] = []
                    if visual_change:
                        parts.append("visual change detected")
                    if gone_lower is not None:
                        parts.append(f"'{text_gone}' gone")
                    if q_lower is not None:
                        parts.append(f"'{text}' present")
                    return ActionResult(
                        ok=True,
                        action="wait_for",
                        effect="confirmed",
                        verified=True,
                        message=f"Matched ({', '.join(parts)}) in '{win.title}' ({win.window_id}).",
                        details=details,
                    )

            rem_sleep = deadline - time.monotonic()
            if rem_sleep <= 0:
                break
            time.sleep(min(interval_sec, rem_sleep))

        return ActionResult(
            ok=False,
            action="wait_for",
            code="timeout",
            effect="suspected_noop",
            message=f"Timed out after {timeout_ms}ms waiting for window/text condition.",
        )
