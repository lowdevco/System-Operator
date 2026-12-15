"""Abstract desktop automation backend interface."""

from __future__ import annotations

from abc import ABC, abstractmethod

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


class DesktopBackend(ABC):
    """Platform-specific desktop automation driver."""

    @abstractmethod
    def health_check(self) -> dict:
        """Return runtime readiness, desktop session status, and display info."""

    def desktop_ready(self) -> tuple[bool, str]:
        """Return (usable, detail) for the desktop that receives the user's input."""
        return True, "Desktop check not implemented for this backend."

    def list_popups(self, window_id: str) -> list[dict]:
        """List visible popup/dialog surfaces owned by window_id (dicts with window_id, class_name, title)."""
        return []

    def control_state(self) -> str:
        """Return the human control latch: 'running', 'paused' or 'stopped'."""
        return "running"

    @abstractmethod
    def list_apps(self) -> list[AppInfo]:
        """List running desktop applications with visible windows."""

    @abstractmethod
    def list_windows(
        self,
        app: str | None = None,
        include_minimized: bool = False,
    ) -> list[WindowInfo]:
        """List open desktop windows, optionally filtered by app/title."""

    @abstractmethod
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
        """Capture accessibility tree and/or screenshot for a window."""

    @abstractmethod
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
        """Move pointer over a UI element or coordinate to reveal hover states."""

    @abstractmethod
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
        """Click a UI element or screen/image coordinate."""

    @abstractmethod
    def set_value(
        self,
        store: SnapshotStore,
        element: str,
        value: str,
        delivery_mode: DeliveryMode = "background",
    ) -> ActionResult:
        """Set a control's value directly and verify via read-back."""

    @abstractmethod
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
        """Type text into an element or focused control."""

    @abstractmethod
    def press_key(
        self,
        keys: str,
        window_id: str | None = None,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
    ) -> ActionResult:
        """Send a key or modifier+key chord."""

    @abstractmethod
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
        """Scroll a container or at a coordinate, optionally stopping once until_text appears."""

    @abstractmethod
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
        """Drag from one element/coordinate to another."""

    @abstractmethod
    def focus_window(
        self,
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> ActionResult:
        """Inspect or optionally raise a window."""

    @abstractmethod
    def launch_app(
        self,
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
    ) -> ActionResult:
        """Launch a desktop application and optionally wait/keep focus in background."""

    @abstractmethod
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
        """Wait until a window, accessibility text, or visual frame condition is met."""
