"""Structured data models for System Operator MCP."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

CaptureMode = Literal["ax", "som", "vision"]
CoordinateSpace = Literal["screen", "image"]
DeliveryMode = Literal["background", "foreground"]
EffectVerdict = Literal["confirmed", "unverifiable", "suspected_noop"]
MouseButton = Literal["left", "right", "middle"]
ScrollDirection = Literal["up", "down", "left", "right"]


class WindowInfo(BaseModel):
    """Metadata describing a top-level desktop window."""

    window_id: str
    title: str
    app: str
    pid: int
    bounds: list[int]  # [x, y, width, height]
    is_foreground: bool = False
    is_minimized: bool = False
    is_elevated: bool | None = None
    class_name: str = ""


class AppInfo(BaseModel):
    """Metadata describing a running desktop application with visible windows."""

    app: str
    pids: list[int]
    window_count: int
    primary_window_id: str
    titles: list[str] = Field(default_factory=list)


class ElementNode(BaseModel):
    """An accessible UI element scoped to a specific capture snapshot."""

    ref: str
    index: int
    role: str
    name: str = ""
    value: str | None = None
    automation_id: str | None = None
    class_name: str = ""
    bounds: list[int]  # [x, y, width, height]
    enabled: bool = True
    focused: bool = False
    offscreen: bool = False
    patterns: list[str] = Field(default_factory=list)
    runtime_id: tuple[int, ...] | None = Field(default=None, exclude=True)
    hwnd: int | None = Field(default=None, exclude=True)

    def signature(self) -> tuple[Any, ...]:
        """Return a stable fingerprint for diffing across snapshots."""
        return (
            self.role,
            self.name,
            self.value,
            self.automation_id,
            self.class_name,
            tuple(self.bounds),
            self.enabled,
            self.focused,
            self.offscreen,
            tuple(self.patterns),
        )

    def to_compact_line(self) -> str:
        """Render a token-efficient line similar to SOM/AX element listings."""
        x, y, w, h = self.bounds
        parts = [f"[{self.ref}]", self.role]
        if self.name:
            parts.append(repr(self.name))
        if self.value is not None and self.value != "":
            truncated = self.value if len(self.value) <= 60 else self.value[:57] + "..."
            parts.append(f"val={truncated!r}")
        if self.automation_id:
            parts.append(f"id={self.automation_id}")
        flags: list[str] = []
        if not self.enabled:
            flags.append("disabled")
        if self.focused:
            flags.append("focused")
        if self.offscreen:
            flags.append("offscreen")
        if self.patterns:
            flags.append("pat=" + ",".join(self.patterns))
        if flags:
            parts.append("(" + " ".join(flags) + ")")
        parts.append(f"@({x},{y},{w},{h})")
        return " ".join(parts)


class CaptureResult(BaseModel):
    """Result of capturing a window's accessibility tree and/or visual frame."""

    ok: bool = True
    snapshot_id: str | None = None
    mode: CaptureMode = "ax"
    window: WindowInfo | None = None
    element_count: int = 0
    total_matched: int = 0
    truncated: bool = False
    since_previous: bool = False
    elements: list[ElementNode] = Field(default_factory=list)
    removed_refs: list[str] = Field(default_factory=list)
    popups: list[dict[str, Any]] = Field(default_factory=list)
    image_base64: str | None = Field(default=None, exclude=True)
    image_mime_type: str = "image/jpeg"
    ocr_lines: list[str] = Field(default_factory=list)
    capture_source: str | None = None
    window_bounds: list[int] | None = None
    capture_bounds: list[int] | None = None
    image_size: list[int] | None = None
    scale_factor: list[float] | None = None
    code: str | None = None
    message: str = ""
    warnings: list[str] = Field(default_factory=list)


class BatchStep(BaseModel):
    """Single step inside run_steps batch execution."""

    tool: str = Field(
        description=(
            "click, type_text, press_key, set_value, scroll, drag, hover, launch_app, or wait_for."
        )
    )
    args: dict[str, Any] = Field(
        default_factory=dict,
        description="Arguments, same as act()/launch_app()/wait_for().",
    )


class EscalationHint(BaseModel):
    """Structured guidance when an action should climb the verify->escalate ladder."""

    recommended: Literal["px", "foreground", "native_io"]
    reason: str


class ActionResult(BaseModel):
    """Structured result returned by every input/control tool."""

    ok: bool
    action: str
    delivery_mode: DeliveryMode | None = None
    effect: EffectVerdict | None = None
    verified: bool = False
    code: str | None = None
    message: str
    escalation: EscalationHint | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _default_error_effect(self) -> ActionResult:
        """Ensure failed actions always carry a structured effect verdict for loop guards."""
        if not self.ok and self.effect is None:
            self.effect = "suspected_noop"
        return self
