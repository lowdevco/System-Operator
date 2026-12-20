"""Fallback backend for platforms without a native driver yet."""

from __future__ import annotations

import platform

from .. import __version__
from ..models import (
    ActionResult,
    AppInfo,
    CaptureMode,
    CaptureResult,
    CoordinateSpace,
    DeliveryMode,
    MouseButton,
    ScrollDirection,
    WindowInfo,
)
from ..snapshots import SnapshotStore
from ..safety import SafetyGuard
from .base import DesktopBackend


class UnsupportedPlatformBackend(DesktopBackend):
    """Returns structured unsupported_platform errors on non-Windows OSes."""

    def __init__(self) -> None:
        self._system = platform.system()

    def unsupported_details(self) -> dict:
        """Structured unsupported_platform payload for non-ActionResult endpoints."""
        return {
            "ok": False,
            "platform": self._system,
            "code": "unsupported_platform",
            "message": (
                f"Native driver for '{self._system}' is not implemented in system-operator-mcp v0.1.0 yet. "
                "Currently native UIA background-first automation is supported on Windows 10/11."
            ),
        }

    def _err(self, action: str) -> ActionResult:
        return ActionResult(
            ok=False,
            action=action,
            code="unsupported_platform",
            effect="suspected_noop",
            message=(
                f"Native driver for '{self._system}' is not implemented in system-operator-mcp v0.1.0 yet. "
                "Currently native UIA background-first automation is supported on Windows 10/11."
            ),
        )

    def health_check(self) -> dict:
        return {
            "ok": False,
            "platform": self._system,
            "code": "unsupported_platform",
            "message": f"Platform '{self._system}' is not supported by the native backend yet.",
        }

    def list_apps(self) -> list[AppInfo]:
        return []

    def list_windows(self, app: str | None = None, include_minimized: bool = False) -> list[WindowInfo]:
        return []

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
        return CaptureResult(
            ok=False,
            mode=mode,
            code="unsupported_platform",
            message=f"Platform '{self._system}' is not supported by the native backend yet.",
        )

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
        return self._err("hover")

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
        return self._err("click")

    def set_value(
        self,
        store: SnapshotStore,
        element: str,
        value: str,
        delivery_mode: DeliveryMode = "background",
    ) -> ActionResult:
        return self._err("set_value")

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
        return self._err("type_text")

    def press_key(
        self,
        keys: str,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
    ) -> ActionResult:
        return self._err("press_key")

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
        return self._err("scroll")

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
        return self._err("drag")

    def focus_window(
        self,
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> ActionResult:
        return self._err("focus_window")

    def launch_app(
        self,
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
    ) -> ActionResult:
        return self._err("launch_app")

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
        return self._err("wait_for")


def get_default_backend(safety: SafetyGuard | None = None) -> DesktopBackend:
    """Instantiate the desktop backend matching the current OS."""
    if platform.system() == "Windows":
        from .windows import WindowsBackend

        return WindowsBackend(safety=safety)
    return UnsupportedPlatformBackend()


def health_report(backend: DesktopBackend, safety: SafetyGuard) -> dict:
    """Shared diagnostics for the CLI and MCP without importing the server in doctor."""
    info = backend.health_check()
    info["version"] = __version__
    info["safety"] = {
        "allow_sensitive_apps": safety.config.allow_sensitive_apps,
        "max_mutations_without_capture": safety.config.max_mutations_without_capture,
        "max_total_actions": safety.config.max_total_actions,
        "max_consecutive_noops": safety.config.max_consecutive_noops,
        "total_actions": safety.total_actions,
        "mutations_since_capture": safety.mutations_since_capture,
    }
    return info
