"""MCP server definition and runtime orchestration for System Operator."""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import TypeAdapter, ValidationError

from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from . import __version__
from .backends import get_default_backend, health_report
from .backends.base import DesktopBackend
from .models import (
    ActionResult,
    BatchStep,
    CaptureMode,
    CaptureResult,
    CoordinateSpace,
    DeliveryMode,
    MouseButton,
    ScrollDirection,
)
from .safety import SafetyGuard, SafetyViolation
from .snapshots import SnapshotResolutionError, SnapshotStore

SERVER_INSTRUCTIONS = (
    "Native desktop GUI driver. Use shell/file tools for files and data, browser tools for web pages; "
    "use these only for native desktop apps. Loop: capture(app=..., mode='ax') -> act(...) or run_steps(...) "
    "-> read the returned capture_after diff (no separate capture needed). Use element handles like 's1:4' "
    "or name=. Once you have seen the window, batch known steps (type_text, press_key, file_dialog) into one "
    "run_steps instead of one call per turn. "
    "Escalate to delivery_mode='foreground' or mode='som' pixels only when a result says so."
)


DEFAULT_MAX_ELEMENTS = 60
ACTION_SETTLE_SEC = 0.15

ActAction = Literal["click", "type_text", "press_key", "set_value", "scroll", "drag", "hover", "file_dialog"]
MAX_BATCH_STEPS = 15
MAX_PLAN_STEPS = 2000

# Next step per failure code: (who acts, what to do). Attached only to failed results.
RECOVERY: dict[str, tuple[str, str]] = {
    "stale": ("agent", "capture() the window again and use the new handles; nothing was sent."),
    "not_found": ("agent", "capture() (or list_windows) to see what exists, then retarget; nothing was sent."),
    "invalid_args": ("agent", "fix the arguments named in the message and retry once; nothing was sent."),
    "background_unavailable": ("agent", "retry once with delivery_mode='foreground'."),
    "verification_failed": ("agent", "check capture_after; for Electron/WebView inputs use type_text with clear_first=True, delivery_mode='foreground'."),
    "focus_failed": ("agent", "focus_window(raise_window=True), then retry once."),
    "input_failed": ("human", "GUI input is being swallowed; switch to files/CLI or ask the user to do this step."),
    "uipi_denied": ("human", "the target runs as admin; ask the user to do this step or run the client elevated."),
    "read_only": ("agent", "this control is read-only; find the editable control or another path."),
    "disabled": ("agent", "the control is disabled; complete the step that enables it first."),
    "launch_failed": ("agent", "check the program path/name; nothing was started."),
    "timeout": ("agent", "inspect capture_after; never replay the earlier action blindly."),
    "aborted": ("agent", "the app showed a failure label; read capture_after and report or fix the cause."),
    "blocked_safety": ("agent", "this input is blocked by policy; choose a different action."),
    "blocked_sensitive_app": ("human", "sensitive window (passwords/UAC/security); ask the user to do it."),
    "observation_required": ("agent", "capture the target window before continuing."),
    "budget_exceeded": ("human", "action budget used up; summarize progress and ask the user to continue."),
    "loop_detected": ("agent", "repeated no-op on the same target; escalate (foreground/pixels) or stop."),
    "paused_by_user": ("human", "the user paused control; wait and ask them to press Resume on the control bar."),
    "stopped_by_user": ("human", "the user stopped you (Esc/Stop); stop, report what was done, and wait for instructions."),
    "desktop_unavailable": ("human", "the screen is locked, a secure prompt is up, or the client runs on a hidden desktop; ask the user."),
    "dialog_not_found": ("agent", "click the app's Open/Save/Browse control first, then retry file_dialog."),
    "confirm_required": ("agent", "a confirmation (e.g. overwrite) appeared; ask the user before accepting it."),
    "dialog_still_open": ("agent", "capture the dialog window to read its error; do not resend blindly."),
    "plan_step_unconfirmed": ("agent", "capture() to check whether the pending step landed, then rerun with resolve_pending='landed' or 'none'."),
    "ledger_mismatch": ("agent", "the plan changed; use a new ledger_file."),
    "unsupported_platform": ("human", "this backend only supports Windows."),
}


def _with_recovery(payload: dict[str, Any]) -> dict[str, Any]:
    if not payload.get("ok", True) and payload.get("code") in RECOVERY:
        by, step = RECOVERY[payload["code"]]
        payload["recovery"] = {"by": by, "next": step}
    return payload


class _TimingLog:
    """Bounded local JSONL of per-call timings: service time and the gap since the previous call.

    Records only tool/action names, outcome codes and milliseconds; never screen text, values or paths.
    The gap approximates model/host time between calls, the part that dominates wall time.
    """

    def __init__(self) -> None:
        self.enabled = os.environ.get("SYSTEM_OPERATOR_TIMINGS", "1").strip() != "0"
        if "PYTEST_CURRENT_TEST" in os.environ and "SYSTEM_OPERATOR_TIMINGS_FILE" not in os.environ:
            self.enabled = False
        default_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "system-operator"
        self.path = Path(os.environ.get("SYSTEM_OPERATOR_TIMINGS_FILE") or default_dir / "timings.jsonl")
        self.max_bytes = 1_000_000
        self._lock = threading.Lock()
        self._last_end: float | None = None
        self._session = f"{os.getpid()}-{int(time.time())}"

    def record(self, tool: str, action: str | None, ok: bool | None, code: str | None, t0: float, t1: float) -> None:
        if not self.enabled:
            return
        with self._lock:
            gap = None if self._last_end is None else round((t0 - self._last_end) * 1000, 1)
            self._last_end = t1
            row = {
                "ts": round(time.time(), 3),
                "session": self._session,
                "tool": tool,
                "action": action,
                "ok": ok,
                "code": code,
                "ms": round((t1 - t0) * 1000, 1),
                "gap_ms": gap,
            }
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                if self.path.exists() and self.path.stat().st_size > self.max_bytes:
                    os.replace(self.path, self.path.with_suffix(".jsonl.1"))
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({k: v for k, v in row.items() if v is not None}) + "\n")
            except OSError:
                pass  # timing is best-effort; never fail a tool call over it


def _outcome(result: Any) -> tuple[bool | None, str | None]:
    try:
        if isinstance(result, CallToolResult) and result.content and result.content[0].type == "text":
            data = json.loads(result.content[0].text)
        elif isinstance(result, dict):
            data = result
        else:
            return None, None
        error = data.get("failed") or next((step for step in data.get("results", []) if not step.get("ok")), {})
        return data.get("ok"), data.get("code") or error.get("code")
    except Exception:
        return None, None


def _json_text(payload: Any) -> TextContent:
    return TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


_SLIM_WINDOW_KEYS = ("window_id", "title", "is_foreground")


def _format_capture_payload(
    cap: CaptureResult,
    sent_windows: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize CaptureResult into a token-lean dict using compact element lines.

    Default-valued fields are dropped. With sent_windows, a window already described
    unchanged earlier in the session is reduced to window_id/title/is_foreground.
    """
    data = cap.model_dump(exclude_none=True, exclude_defaults=True, exclude={"elements", "window", "window_bounds"})
    data["ok"] = cap.ok
    data["mode"] = cap.mode
    if cap.ok:
        data.pop("message", None)  # "Captured '<title>'..." repeats the window block
    if cap.image_base64 and cap.mode in ("som", "vision"):
        data["image_mime_type"] = cap.image_mime_type
    else:
        data.pop("image_mime_type", None)
    if cap.total_matched == cap.element_count:
        data.pop("total_matched", None)
    if cap.window is not None:
        win = cap.window.model_dump(exclude_none=True, exclude_defaults=True)
        win["window_id"] = cap.window.window_id
        if sent_windows is not None:
            stable = {k: v for k, v in win.items() if k != "is_foreground"}
            if sent_windows.get(cap.window.window_id) == stable:
                win = {k: getattr(cap.window, k) for k in _SLIM_WINDOW_KEYS}
            else:
                sent_windows[cap.window.window_id] = stable
        data["window"] = win
    data["elements"] = [el.to_compact_line() for el in cap.elements]
    if cap.ocr_lines:
        data["ocr_lines"] = cap.ocr_lines  # bounds are image pixels: use coordinate_space='image'
    if cap.since_previous and not cap.elements and not cap.removed_refs:
        data["note"] = "No element changes since the previous capture of this window."
    return data


def _text_only_mode() -> bool:
    return os.environ.get("SYSTEM_OPERATOR_TEXT_ONLY", "0").strip() == "1"


def _append_capture_image(
    content: list[TextContent | ImageContent],
    cap: CaptureResult | None,
    payload_dict: dict[str, Any] | None = None,
) -> None:
    """Attach ImageContent when enabled, or annotate payload cleanly in text-only router mode."""
    if cap is None or not cap.ok or not cap.image_base64 or cap.mode not in ("som", "vision"):
        return
    if _text_only_mode():
        if payload_dict is not None:
            payload_dict["image_omitted"] = "SYSTEM_OPERATOR_TEXT_ONLY=1"
        return
    content.append(
        ImageContent(
            type="image",
            data=cap.image_base64,
            mimeType=cap.image_mime_type,
        )
    )


def _capture_to_tool_result(
    cap: CaptureResult,
    sent_windows: dict[str, dict[str, Any]] | None = None,
) -> CallToolResult:
    data = _with_recovery(_format_capture_payload(cap, sent_windows))
    content: list[TextContent | ImageContent] = []
    _append_capture_image(content, cap, data)
    content.insert(0, _json_text(data))
    return CallToolResult(content=content, isError=False)


def _action_to_tool_result(
    res: ActionResult,
    follow_up: CaptureResult | None = None,
    sent_windows: dict[str, dict[str, Any]] | None = None,
) -> CallToolResult:
    payload = _with_recovery(res.model_dump(exclude_none=True))
    if follow_up is not None:
        payload["capture_after"] = _format_capture_payload(follow_up, sent_windows)

    content: list[TextContent | ImageContent] = []
    _append_capture_image(content, follow_up, payload.get("capture_after") if follow_up is not None else None)
    content.insert(0, _json_text(payload))
    return CallToolResult(content=content, isError=False)


class _TransientStoreProxy:
    """SnapshotStore proxy for internal name resolution without clobbering caller snapshots."""

    def __init__(self, store: SnapshotStore) -> None:
        self._store = store

    def next_snapshot_id(self) -> str:
        return self._store.next_snapshot_id()

    def save(
        self,
        snapshot_id: str,
        window: Any,
        elements: list[Any],
        capture_bounds: list[int] | None = None,
        image_size: list[int] | None = None,
        update_element_latest: bool = True,
        since: str | None = None,
        transient: bool = False,
    ) -> Any:
        has_existing = self._store.get_latest_for_window(window.window_id) is not None
        return self._store.save(
            snapshot_id=snapshot_id,
            window=window,
            elements=elements,
            capture_bounds=capture_bounds,
            image_size=image_size,
            update_element_latest=not has_existing and update_element_latest,
            since=since,
            transient=has_existing or transient,
        )


@functools.lru_cache(maxsize=64)
def _step_types(handler: Callable[..., Any]) -> dict[str, TypeAdapter]:
    # Use the actual handler annotations, including Literal choices, without coercing JSON.
    return {name: TypeAdapter(param.annotation)
            for name, param in inspect.signature(handler, eval_str=True).parameters.items() if name != "self"}


class DesktopRuntime:
    """Coordinates desktop backend, snapshot store, and safety guardrails."""

    def __init__(
        self,
        backend: DesktopBackend | None = None,
        safety: SafetyGuard | None = None,
        store: SnapshotStore | None = None,
    ) -> None:
        self.safety = safety or SafetyGuard()
        self.store = store or SnapshotStore()
        self.backend = backend or get_default_backend(safety=self.safety)
        if backend is not None and hasattr(self.backend, "_safety"):
            if safety is not None:
                self.backend._safety = self.safety
            else:
                self.safety = self.backend._safety
        self._tls = threading.local()
        # Only explicit tree-change waits need the previous search scope.
        self._capture_opts: dict[str, dict[str, Any]] = {}
        # Window descriptions already sent to the model (for slim repeats).
        self.sent_windows: dict[str, dict[str, Any]] = {}

    def health_check(self) -> dict[str, Any]:
        return health_report(self.backend, self.safety)

    def list_apps(self) -> dict[str, Any]:
        apps = self.backend.list_apps()
        if not apps and hasattr(self.backend, "unsupported_details"):
            return self.backend.unsupported_details()
        return {
            "ok": True,
            "count": len(apps),
            "apps": [a.model_dump(exclude_none=True) for a in apps],
        }

    def list_windows(
        self,
        app: str | None = None,
        include_minimized: bool = False,
    ) -> dict[str, Any]:
        wins = self.backend.list_windows(app=app, include_minimized=include_minimized)
        if not wins and hasattr(self.backend, "unsupported_details"):
            return self.backend.unsupported_details()
        return {
            "ok": True,
            "count": len(wins),
            "windows": [w.model_dump(exclude_none=True) for w in wins],
        }

    def capture(
        self,
        app: str | None = None,
        window_id: str | None = None,
        mode: CaptureMode = "ax",
        query: str | None = None,
        max_elements: int = DEFAULT_MAX_ELEMENTS,
        max_depth: int = 18,
        since: str | None = None,
        region: list[int] | None = None,
        include_offscreen: bool = False,
        ocr: bool = False,
    ) -> CaptureResult:
        if since is not None and since != "latest":
            return CaptureResult(
                ok=False,
                mode=mode,
                code="invalid_args",
                message=f"Unsupported since='{since}'. Use since='latest' or omit it.",
            )
        if region is not None:
            if (
                not isinstance(region, (list, tuple))
                or len(region) != 4
                or any(not isinstance(v, int) or isinstance(v, bool) for v in region)
                or region[2] <= 0
                or region[3] <= 0
            ):
                return CaptureResult(
                    ok=False,
                    mode=mode,
                    code="invalid_args",
                    message="region must be [x, y, width, height] with positive width and height.",
                )
        cap = self.backend.capture(
            store=self.store,
            app=app,
            window_id=window_id,
            mode=mode,
            query=query,
            max_elements=max_elements,
            max_depth=max_depth,
            since=since,
            region=region,
            include_offscreen=include_offscreen,
            ocr=ocr,
        )
        if cap.ok:
            self.safety.record_capture()
            if cap.window is not None and mode in ("ax", "som") and region is None:
                self._capture_opts[cap.window.window_id] = {
                    "query": query,
                    "max_elements": max_elements,
                    "max_depth": max_depth,
                    "include_offscreen": include_offscreen,
                }
        return cap

    def _run_mutation(
        self,
        action_name: str,
        target_key: str,
        fn: Callable[[], ActionResult],
        precheck: Callable[[], None] | None = None,
        capture_after: bool | None = None,
        capture_window_id: str | None | Callable[[], str | None] = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        """Run fn under safety guards.

        capture_after: True = always observe; False = never; None (auto) = observe only when
        the target window is known (never silently captures whatever happens to be in front).
        The observation is a since='latest' diff when the window was captured before.
        """
        try:
            self._gate()
            if precheck is not None:
                precheck()
            self.safety.before_mutation(target_key)
            res = fn()
            if res.code not in ("blocked_sensitive_app", "blocked_safety", "uipi_denied", "invalid_args"):
                self.safety.record_effect(target_key, res.effect)
        except (SafetyViolation, SnapshotResolutionError) as exc:
            res = self._fail(action_name, exc.code, exc.message)

        resolved_cap_win = capture_window_id() if callable(capture_window_id) else capture_window_id
        self._tls.last_window_id = resolved_cap_win

        follow_up: CaptureResult | None = None
        if res.ok and (capture_after or (capture_after is None and resolved_cap_win)):
            settle = getattr(self._tls, "settle_sec", None)
            if settle is None and res.verified and action_name in ("set_value", "type_text", "file_dialog"):
                settle = 0.0  # backend already read back the result
            follow_up = self._observe_after_action(resolved_cap_win, capture_mode, settle)
        return res, follow_up

    def _gate(self) -> None:
        """Refuse input while the human has paused/stopped control or the input desktop is unusable."""
        state = self.backend.control_state()
        if state == "paused":
            raise SafetyViolation("paused_by_user", "The user paused agent control on the control bar. No input was sent.")
        if state == "stopped":
            raise SafetyViolation("stopped_by_user", "The user stopped agent control (Esc or Stop). No input was sent.")
        ok, detail = self.backend.desktop_ready()
        if not ok:
            raise SafetyViolation("desktop_unavailable", f"{detail} No input was sent.")

    def _observe_after_action(
        self, window_id: str | None, mode: CaptureMode, settle_sec: float | None = None
    ) -> CaptureResult:
        """Capture a diff of window_id after an action, without inheriting a previous search filter."""
        if settle_sec is None:
            settle_sec = getattr(self._tls, "settle_sec", None)
        # let async UI (UIA invoke, Electron re-render) catch up
        time.sleep(ACTION_SETTLE_SEC if settle_sec is None else settle_sec)
        return self.capture(window_id=window_id, mode=mode, since="latest")

    def _window_id_from_element(
        self,
        element: str | None,
        explicit_window_id: str | None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
    ) -> str | None:
        if explicit_window_id:
            return explicit_window_id
        if element and ":" in element:
            try:
                rec, _ = self.store.resolve(element)
                return rec.window.window_id
            except SnapshotResolutionError:
                return None
        if coordinate_space == "image":
            try:
                _, rec = self.store.map_image_coordinate([0, 0], snapshot_id=snapshot_id)
                return rec.window.window_id
            except SnapshotResolutionError:
                return None
        return None

    def _resolve_window_id(
        self,
        app: str | None = None,
        window_id: str | None = None,
    ) -> str:
        """Resolve an explicit window_id, matching app window, or current foreground window."""
        if window_id:
            return window_id
        wins = self.backend.list_windows(app=app, include_minimized=False)
        if not wins and app is not None:
            wins = self.backend.list_windows(app=app, include_minimized=True)
        if not wins:
            if hasattr(self.backend, "unsupported_details"):
                details = self.backend.unsupported_details()
                raise SnapshotResolutionError(
                    details.get("code", "unsupported_platform"),
                    details.get("message", "Unsupported platform."),
                )
            raise SnapshotResolutionError("not_found", f"No visible window found for app={app!r}.")
        if app is None:
            fg = [w for w in wins if w.is_foreground]
            if fg:
                return fg[0].window_id
        return wins[0].window_id

    def _resolve_image_snapshot_id(
        self,
        coordinate_space: CoordinateSpace,
        snapshot_id: str | None,
        window_id: str | None,
    ) -> str | None:
        if coordinate_space != "image" or snapshot_id is not None or window_id is None:
            return snapshot_id
        sid = self.store.get_latest_image_snapshot_id(window_id=window_id)
        if sid is None:
            raise SnapshotResolutionError(
                "stale",
                f"No image snapshot available for window '{window_id}'. Call capture(window_id='{window_id}', mode='som' or 'vision') first.",
            )
        return sid

    def _match_elements(
        self,
        elements: list[Any],
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
    ) -> list[Any]:
        role_l = (role or "").strip().lower() or None
        aid_l = (automation_id or "").strip().lower() or None
        name_l = (name or "").strip().lower() or None

        pool = [e for e in elements if role_l is None or e.role.lower() == role_l]
        if aid_l:
            pool = [e for e in pool if (e.automation_id or "").strip().lower() == aid_l]
        if not pool:
            return []

        if name_l:
            exact_name = [e for e in pool if e.name.strip().lower() == name_l]
            matches = exact_name if exact_name else [e for e in pool if name_l in e.name.lower()]
        elif role_l or aid_l:
            matches = pool
        else:
            matches = []

        if len(matches) > 1:
            matches = sorted(matches, key=lambda e: (not e.enabled, e.offscreen))
        return matches

    def _resolve_element_ref(
        self,
        element: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
    ) -> tuple[str | None, str | None]:
        """Resolve an opaque handle directly or lazily without superseding caller snapshots or resetting safety budgets."""
        if element is not None:
            return element, self._window_id_from_element(element, window_id)
        if not any([(name or "").strip(), (automation_id or "").strip(), (role or "").strip()]):
            if app is not None and window_id is None:
                return None, self._resolve_window_id(app=app, window_id=None)
            return None, window_id

        wid = self._resolve_window_id(app=app, window_id=window_id)

        def _lookup_capture(query_val: str | None, max_els: int) -> CaptureResult:
            proxy = _TransientStoreProxy(self.store)
            cap = self.backend.capture(
                store=proxy,  # type: ignore[arg-type]
                window_id=wid,
                mode="ax",
                query=query_val,
                max_elements=max_els,
            )
            if not cap.ok:
                if cap.code == "blocked_sensitive_app":
                    raise SafetyViolation(cap.code, cap.message)
                raise SnapshotResolutionError(cap.code or "not_found", cap.message)
            return cap

        rec = self.store.get_latest_for_window(wid)
        matches = self._match_elements(
            rec.elements_list, name=name, automation_id=automation_id, role=role
        ) if rec else []

        if not matches:
            q_val = automation_id or name
            cap = _lookup_capture(q_val, 80 if q_val else 300)
            matches = self._match_elements(cap.elements, name=name, automation_id=automation_id, role=role)

        if not matches:
            raise SnapshotResolutionError(
                "not_found",
                f"No element matching name={name!r}, automation_id={automation_id!r}, role={role!r} in window '{wid}'.",
            )
        return matches[0].ref, wid

    def hover(
        self,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode = "foreground",
        bring_to_front: bool = True,
        capture_after: bool = False,
        capture_mode: CaptureMode = "som",
    ) -> tuple[ActionResult, CaptureResult | None]:
        resolved_win_box: list[str | None] = [
            self._window_id_from_element(element, window_id, coordinate_space, snapshot_id)
        ]
        defer_restore_prev_fg: str | None = None
        backend_bring_to_front = bring_to_front
        if capture_after and delivery_mode == "foreground" and not bring_to_front:
            try:
                wins = self.backend.list_windows(include_minimized=False)
                defer_restore_prev_fg = next((w.window_id for w in wins if w.is_foreground), None)
            except Exception:
                defer_restore_prev_fg = None
            backend_bring_to_front = True

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            eff_sid = self._resolve_image_snapshot_id(coordinate_space, snapshot_id, resolved_win)
            resolved_win_box[0] = (
                resolved_win
                or self._window_id_from_element(resolved_el, window_id, coordinate_space, eff_sid)
                or resolved_win_box[0]
            )
            return self.backend.hover(
                store=self.store,
                element=resolved_el,
                coordinate=coordinate,
                coordinate_space=coordinate_space,
                snapshot_id=eff_sid,
                window_id=resolved_win,
                delivery_mode=delivery_mode,
                bring_to_front=backend_bring_to_front,
            )

        target_key = f"hover:{resolved_win_box[0] or app}:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{delivery_mode}"
        res, fu = self._run_mutation(
            "hover",
            target_key,
            _exec,
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )
        if (
            defer_restore_prev_fg is not None
            and defer_restore_prev_fg != resolved_win_box[0]
            and (res.ok or res.code == "input_failed")
        ):
            try:
                self.backend.focus_window(window_id=defer_restore_prev_fg, raise_window=True)
            except Exception:
                pass
        return res, fu

    def click(
        self,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        button: MouseButton = "left",
        clicks: int = 1,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        resolved_win_box: list[str | None] = [
            self._window_id_from_element(element, window_id, coordinate_space, snapshot_id)
        ]

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            eff_sid = self._resolve_image_snapshot_id(coordinate_space, snapshot_id, resolved_win)
            resolved_win_box[0] = (
                resolved_win
                or self._window_id_from_element(resolved_el, window_id, coordinate_space, eff_sid)
                or resolved_win_box[0]
            )
            return self.backend.click(
                store=self.store,
                element=resolved_el,
                coordinate=coordinate,
                coordinate_space=coordinate_space,
                snapshot_id=eff_sid,
                window_id=resolved_win,
                button=button,
                clicks=clicks,
                delivery_mode=delivery_mode,
                bring_to_front=bring_to_front,
            )

        target_key = f"click:{resolved_win_box[0] or app}:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{button}:{clicks}:{delivery_mode}"
        return self._run_mutation(
            "click",
            target_key,
            _exec,
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def set_value(
        self,
        value: str,
        element: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode = "background",
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        if not isinstance(value, str):
            return (
                ActionResult(
                    ok=False,
                    action="set_value",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="value must be a string.",
                ),
                None,
            )
        resolved_win_box: list[str | None] = [self._window_id_from_element(element, window_id)]

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            resolved_win_box[0] = (
                resolved_win or self._window_id_from_element(resolved_el, window_id) or resolved_win_box[0]
            )
            if resolved_el is None:
                return ActionResult(
                    ok=False,
                    action="set_value",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="Provide 'element' or name/automation_id/role to target.",
                )
            return self.backend.set_value(
                store=self.store,
                element=resolved_el,
                value=value,
                delivery_mode=delivery_mode,
            )

        target_key = f"set_value:{resolved_win_box[0] or app}:{element or name or automation_id or app or resolved_win_box[0]}:{delivery_mode}"
        return self._run_mutation(
            "set_value",
            target_key,
            _exec,
            precheck=lambda: self.safety.check_text_input(value),
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def type_text(
        self,
        text: str,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        clear_first: bool = False,
        press_enter: bool = False,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        if not isinstance(text, str):
            return (
                ActionResult(
                    ok=False,
                    action="type_text",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="text must be a string.",
                ),
                None,
            )
        resolved_win_box: list[str | None] = [
            self._window_id_from_element(element, window_id, coordinate_space, snapshot_id)
        ]

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            eff_sid = self._resolve_image_snapshot_id(coordinate_space, snapshot_id, resolved_win)
            resolved_win_box[0] = (
                resolved_win
                or self._window_id_from_element(resolved_el, window_id, coordinate_space, eff_sid)
                or resolved_win_box[0]
            )
            return self.backend.type_text(
                store=self.store,
                text=text,
                element=resolved_el,
                coordinate=coordinate,
                coordinate_space=coordinate_space,
                snapshot_id=eff_sid,
                window_id=resolved_win,
                clear_first=clear_first,
                press_enter=press_enter,
                delivery_mode=delivery_mode,
                bring_to_front=bring_to_front,
            )

        target_key = f"type_text:{resolved_win_box[0] or app}:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{delivery_mode}"
        return self._run_mutation(
            "type_text",
            target_key,
            _exec,
            precheck=lambda: self.safety.check_text_input(text),
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def press_key(
        self,
        keys: str,
        element: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode | None = None,
        bring_to_front: bool = False,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        if not isinstance(keys, str):
            return (
                ActionResult(
                    ok=False,
                    action="press_key",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="keys must be a non-empty string.",
                ),
                None,
            )
        normalized_box: list[str] = []
        resolved_win_box: list[str | None] = [self._window_id_from_element(element, window_id)]

        def _pre() -> None:
            normalized_box.append(self.safety.check_shortcut(keys))

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            if resolved_el is not None:
                self.store.resolve(resolved_el)
            resolved_win_box[0] = (
                resolved_win or self._window_id_from_element(resolved_el, window_id) or resolved_win_box[0]
            )
            norm = normalized_box[0] if normalized_box else keys
            if delivery_mode is None:
                res = self.backend.press_key(
                    keys=norm,
                    window_id=resolved_win,
                    delivery_mode="background",
                    bring_to_front=bring_to_front,
                )
                if not res.ok and res.code == "background_unavailable":
                    res = self.backend.press_key(
                        keys=norm,
                        window_id=resolved_win,
                        delivery_mode="foreground",
                        bring_to_front=bring_to_front,
                    )
                return res
            return self.backend.press_key(
                keys=norm,
                window_id=resolved_win,
                delivery_mode=delivery_mode,
                bring_to_front=bring_to_front,
            )

        mode_key = delivery_mode or "auto"
        target_key = f"press_key:{resolved_win_box[0] or app}:{keys.lower()}:{element or name or automation_id or app or resolved_win_box[0] or 'fg'}:{mode_key}"
        return self._run_mutation(
            "press_key",
            target_key,
            _exec,
            precheck=_pre,
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def scroll(
        self,
        direction: ScrollDirection = "down",
        amount: int = 3,
        element: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode = "background",
        bring_to_front: bool = False,
        until_text: str | None = None,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        if not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
            return (
                ActionResult(
                    ok=False,
                    action="scroll",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="amount must be a positive integer.",
                ),
                None,
            )
        resolved_win_box: list[str | None] = [
            self._window_id_from_element(element, window_id, coordinate_space, snapshot_id)
        ]

        def _exec() -> ActionResult:
            resolved_el, resolved_win = self._resolve_element_ref(
                element=element, window_id=window_id, app=app, name=name, automation_id=automation_id, role=role
            )
            eff_sid = self._resolve_image_snapshot_id(coordinate_space, snapshot_id, resolved_win)
            resolved_win_box[0] = (
                resolved_win
                or self._window_id_from_element(resolved_el, window_id, coordinate_space, eff_sid)
                or resolved_win_box[0]
            )
            return self.backend.scroll(
                store=self.store,
                direction=direction,
                amount=amount,
                element=resolved_el,
                coordinate=coordinate,
                coordinate_space=coordinate_space,
                snapshot_id=eff_sid,
                window_id=resolved_win,
                delivery_mode=delivery_mode,
                bring_to_front=bring_to_front,
                until_text=until_text,
            )

        target_key = f"scroll:{resolved_win_box[0] or app}:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{direction}:{delivery_mode}"
        return self._run_mutation(
            "scroll",
            target_key,
            _exec,
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def drag(
        self,
        from_element: str | None = None,
        to_element: str | None = None,
        from_coordinate: list[int] | None = None,
        to_coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace = "screen",
        snapshot_id: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        delivery_mode: DeliveryMode = "foreground",
        bring_to_front: bool = False,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        resolved_win_box: list[str | None] = [
            self._window_id_from_element(from_element or to_element, window_id, coordinate_space, snapshot_id)
        ]

        def _exec() -> ActionResult:
            resolved_win = (
                self._resolve_window_id(app=app, window_id=window_id)
                if (app is not None and window_id is None)
                else window_id
            )
            eff_sid = self._resolve_image_snapshot_id(coordinate_space, snapshot_id, resolved_win)
            resolved_win_box[0] = (
                resolved_win
                or self._window_id_from_element(from_element or to_element, window_id, coordinate_space, eff_sid)
                or resolved_win_box[0]
            )
            return self.backend.drag(
                store=self.store,
                from_element=from_element,
                to_element=to_element,
                from_coordinate=from_coordinate,
                to_coordinate=to_coordinate,
                coordinate_space=coordinate_space,
                snapshot_id=eff_sid,
                window_id=resolved_win,
                delivery_mode=delivery_mode,
                bring_to_front=bring_to_front,
            )

        target_key = f"drag:{resolved_win_box[0] or app}:{from_element or from_coordinate}->{to_element or to_coordinate}:{delivery_mode}"
        return self._run_mutation(
            "drag",
            target_key,
            _exec,
            capture_after=capture_after,
            capture_window_id=lambda: resolved_win_box[0],
            capture_mode=capture_mode,
        )

    def focus_window(
        self,
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> ActionResult:
        target_key = f"focus:{window_id or app or 'fg'}"
        try:
            if raise_window:
                self._gate()
                self.safety.before_mutation(target_key)
            res = self.backend.focus_window(app=app, window_id=window_id, raise_window=raise_window)
        except (SafetyViolation, SnapshotResolutionError) as exc:
            res = ActionResult(
                ok=False,
                action="focus_window",
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )
        else:
            if raise_window and res.code not in ("blocked_sensitive_app", "uipi_denied"):
                self.safety.record_effect(target_key, res.effect)
        return res

    def launch_app(
        self,
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        if not isinstance(program, str) or not program.strip():
            return (
                ActionResult(
                    ok=False,
                    action="launch_app",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="program must be a non-empty string.",
                ),
                None,
            )
        if args is not None and (not isinstance(args, list) or any(not isinstance(a, str) for a in args)):
            return (
                ActionResult(
                    ok=False,
                    action="launch_app",
                    code="invalid_args",
                    effect="suspected_noop",
                    message="args must be a list of strings.",
                ),
                None,
            )
        target_key = f"launch:{program}"
        try:
            self._gate()
            self.safety.check_window_allowed(Path(program).name, app_hint or "")
            self.safety.check_text_input(" ".join([program, *(args or [])]))
            self.safety.before_mutation(target_key)
            res = self.backend.launch_app(
                program=program,
                args=args,
                app_hint=app_hint,
                wait_ms=wait_ms,
                keep_background=keep_background,
            )
        except (SafetyViolation, SnapshotResolutionError) as exc:
            res = ActionResult(
                ok=False,
                action="launch_app",
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )
        else:
            self.safety.record_effect(target_key, res.effect)
        follow_up: CaptureResult | None = None
        if capture_after is not False and res.ok:
            win_info = res.details.get("window")
            if isinstance(win_info, dict) and win_info.get("window_id"):
                self._tls.last_window_id = win_info["window_id"]
                follow_up = self.capture(window_id=win_info["window_id"], mode=capture_mode)
        return res, follow_up

    def wait_for(
        self,
        window_id: str | None = None,
        app: str | None = None,
        text: str | None = None,
        text_gone: str | None = None,
        visual_change: bool = False,
        tree_change: bool = False,
        abort_on: str | None = None,
        timeout_ms: int = 5000,
        poll_interval_ms: int = 500,
        capture_after: bool | None = None,
    ) -> tuple[ActionResult, CaptureResult | None]:
        """Wait for a condition, then (by default) return a diff of the window so no extra capture is needed."""
        if tree_change:
            if text or text_gone or visual_change or abort_on:
                return self._fail("wait_for", "invalid_args", "tree_change cannot be combined with other conditions."), None
            return self._wait_tree_change(window_id, app, timeout_ms, poll_interval_ms, capture_after)
        try:
            res = self.backend.wait_for(
                store=self.store,
                window_id=window_id,
                app=app,
                text=text,
                text_gone=text_gone,
                visual_change=visual_change,
                timeout_ms=timeout_ms,
                poll_interval_ms=poll_interval_ms,
                abort_on=abort_on,
            )
        except (SafetyViolation, SnapshotResolutionError) as exc:
            return self._fail("wait_for", exc.code, exc.message), None
        if capture_after is False or res.code in ("blocked_sensitive_app", "invalid_args"):
            return res, None
        win_info = res.details.get("window") if isinstance(res.details, dict) else None
        wid = win_info.get("window_id") if isinstance(win_info, dict) else window_id
        if wid is None and app:
            try:
                wid = self._resolve_window_id(app=app)
            except SnapshotResolutionError:
                wid = None
        if wid is None:
            return res, None
        return res, self._observe_after_action(wid, "ax", settle_sec=0.0)

    def _wait_tree_change(
        self,
        window_id: str | None,
        app: str | None,
        timeout_ms: int,
        poll_interval_ms: int,
        capture_after: bool | None,
    ) -> tuple[ActionResult, CaptureResult | None]:
        """Poll since='latest' diffs until the window's element list changes."""
        try:
            wid = self._resolve_window_id(app=app, window_id=window_id)
        except SnapshotResolutionError as exc:
            return self._fail("wait_for", exc.code, exc.message), None
        opts = self._capture_opts.get(wid, {})
        if self.store.get_latest_for_window(wid) is None:
            base = self.capture(window_id=wid, **opts)
            if not base.ok:
                return self._fail("wait_for", base.code or "not_found", base.message), None
        deadline = time.monotonic() + max(0.2, min(timeout_ms, 300000) / 1000.0)
        interval = max(0.15, min(poll_interval_ms, 5000) / 1000.0)
        while True:
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            cap = self.capture(window_id=wid, since="latest", **opts)
            if not cap.ok:
                return self._fail("wait_for", cap.code or "not_found", cap.message), None
            if cap.elements or cap.removed_refs:
                res = ActionResult(
                    ok=True,
                    action="wait_for",
                    effect="confirmed",
                    verified=True,
                    message="Element list changed.",
                    details={"window": {"window_id": wid}},
                )
                return res, (None if capture_after is False else cap)
            if time.monotonic() >= deadline:
                res = self._fail("wait_for", "timeout", f"No element change within {timeout_ms}ms.")
                return res, (None if capture_after is False else cap)

    @staticmethod
    def _fail(action: str, code: str, message: str, **details: Any) -> ActionResult:
        return ActionResult(
            ok=False, action=action, code=code, effect="suspected_noop", message=message, details=dict(details)
        )

    def file_dialog(
        self,
        text: str,
        window_id: str | None = None,
        app: str | None = None,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        """Fill an already-open Open/Save picker owned by window_id/app with the path `text` and confirm it.

        The filename is set through UI Automation (no keystrokes, so IME/autocomplete cannot mangle it)
        and read back before the Open/Save button is pressed. An overwrite/confirmation prompt is never
        accepted automatically.
        """
        if not isinstance(text, str) or not text.strip():
            return self._fail("file_dialog", "invalid_args", "text must be the full file path."), None
        owner_box: list[str | None] = [window_id]

        def _exec() -> ActionResult:
            owner = self._resolve_window_id(app=app, window_id=window_id)
            owner_box[0] = owner
            dlg = self._find_file_dialog(owner)
            if dlg is None:
                return self._fail("file_dialog", "dialog_not_found", f"No open file picker is owned by window '{owner}'.")
            # Resolve both controls from one fresh view, never a cached picker with a reused HWND.
            view = self.backend.capture(store=_TransientStoreProxy(self.store), window_id=dlg, mode="ax", max_elements=300)
            if not view.ok or not view.window or view.window.window_id != dlg:
                return self._fail("file_dialog", view.code or "not_found", "Could not inspect the picker.")
            edits = [e for e in view.elements if e.role == "Edit" and e.enabled and not e.offscreen]
            fields = [e for e in edits if e.automation_id in ("1148", "1001")]
            if not fields:
                fields = [e for e in edits if e.name.strip().rstrip(":").lower() == "file name"]
            buttons = [e for e in view.elements if e.automation_id == "1"
                       and e.role in ("Button", "SplitButton") and not e.offscreen]
            if len(fields) != 1 or len(buttons) != 1:
                return self._fail("file_dialog", "not_found", "Cannot identify a unique filename and Open/Save button.")
            field, ok_btn = fields[0].ref, buttons[0].ref
            if self._find_file_dialog(owner, 0) != dlg:
                return self._fail("file_dialog", "dialog_not_found", "Picker ownership changed.")
            self._gate()
            sv = self.backend.set_value(store=self.store, element=field, value=text, delivery_mode="background")
            if sv.ok and not sv.verified:
                return self._fail("file_dialog", "verification_failed", "Filename could not be verified.")
            if not sv.ok:
                return sv.model_copy(update={"action": "file_dialog"})
            self._gate()
            if self._find_file_dialog(owner, 0) != dlg:
                return self._fail("file_dialog", "dialog_not_found", "Picker ownership changed before submit.")
            ck = self.backend.click(store=self.store, element=ok_btn, window_id=dlg, delivery_mode="background")
            if not ck.ok:
                return ck.model_copy(update={"action": "file_dialog"})
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if not any(p.get("window_id") == dlg for p in self.backend.list_popups(owner)):
                    return ActionResult(
                        ok=True,
                        action="file_dialog",
                        effect="confirmed",
                        verified=True,
                        message=f"Picker accepted '{Path(text).name}' and closed.",
                        details={"dialog": dlg},
                    )
                confirm = [p for p in self.backend.list_popups(dlg) if p.get("class_name") == "#32770" and p.get("owned")]
                if confirm:
                    return self._fail(
                        "file_dialog",
                        "confirm_required",
                        f"A confirmation appeared: '{confirm[0].get('title', '')}'. It was not accepted.",
                        dialog=confirm[0].get("window_id"),
                    )
                time.sleep(0.15)
            return self._fail(
                "file_dialog", "dialog_still_open", "The picker is still open (invalid path or an error message).", dialog=dlg
            )

        return self._run_mutation(
            "file_dialog",
            f"file_dialog:{window_id or app or 'fg'}",
            _exec,
            precheck=lambda: self.safety.check_text_input(text),
            capture_after=capture_after,
            capture_window_id=lambda: owner_box[0],
            capture_mode=capture_mode,
        )

    def _find_file_dialog(self, owner: str, timeout_sec: float = 8.0) -> str | None:
        deadline = time.monotonic() + timeout_sec
        while True:
            dialogs = [p for p in self.backend.list_popups(owner) if p.get("class_name") == "#32770" and p.get("owned")]
            if dialogs:
                if len(dialogs) != 1:
                    raise SnapshotResolutionError("ambiguous", "Multiple owned dialogs. Select a single picker first.")
                return dialogs[0]["window_id"]
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.15)

    def _action_handlers(self) -> dict[str, Callable[..., tuple[ActionResult, CaptureResult | None]]]:
        return {
            "click": self.click,
            "type_text": self.type_text,
            "press_key": self.press_key,
            "set_value": self.set_value,
            "scroll": self.scroll,
            "drag": self.drag,
            "hover": self.hover,
            "file_dialog": self.file_dialog,
        }

    def _step_handler(self, tool: str) -> Callable[..., Any] | None:
        if tool == "capture":
            return self._checkpoint
        if tool == "focus_window":
            return self.focus_window
        if tool == "launch_app":
            return self.launch_app
        if tool == "wait_for":
            return self.wait_for
        return self._action_handlers().get(tool)

    def _normalize_args(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
        """Drop None values, map shared names per action, and check them against the handler signature."""
        handler = self._step_handler(tool)
        if handler is None:
            names = ", ".join([*self._action_handlers(), "launch_app", "focus_window", "capture", "wait_for"])
            return {}, f"Unknown action/tool '{tool}'. Use one of: {names}."
        kw = {k: v for k, v in args.items() if v is not None}
        kw.pop("settle_ms", None)
        if tool == "set_value" and "text" in kw and "value" in kw:
            return {}, "Pass only one of text and value."
        if tool == "drag" and any(k in kw and "from_" + k in kw for k in ("element", "coordinate")):
            return {}, "Duplicate drag start."
        if tool == "set_value" and "text" in kw:
            kw.setdefault("value", kw.pop("text"))
        if tool == "drag":
            if "element" in kw:
                kw.setdefault("from_element", kw.pop("element"))
            if "coordinate" in kw:
                kw.setdefault("from_coordinate", kw.pop("coordinate"))
        accepted = inspect.signature(handler).parameters
        unknown = sorted(k for k in kw if k not in accepted)
        missing = [n for n, p in accepted.items() if p.default is p.empty and n not in kw]
        problems = []
        if unknown:
            problems.append(f"does not take: {', '.join(unknown)}")
        if missing:
            shown = ["text" if (tool == "set_value" and n == "value") else n for n in missing]
            problems.append(f"requires: {', '.join(shown)}")
        return kw, (f"'{tool}' " + "; ".join(problems) + ".") if problems else None

    def act(self, action: str, args: dict[str, Any]) -> tuple[ActionResult, CaptureResult | None]:
        """Dispatch one UI action by name. None-valued args fall back to that action's own defaults.

        Shared argument names are mapped per action: set_value takes `text` as its value, and drag
        takes `element`/`coordinate` as its start point. settle_ms overrides the pause before the diff.
        """
        if action not in self._action_handlers():
            known = ", ".join(self._action_handlers())
            return self._fail(str(action), "invalid_args", f"Unknown action '{action}'. Use one of: {known}."), None
        kw, problem = self._normalize_args(action, args)
        if problem:
            return self._fail(action, "invalid_args", f"Action {problem}"), None
        settle_ms = args.get("settle_ms")
        if settle_ms is not None:
            if not isinstance(settle_ms, int) or isinstance(settle_ms, bool) or not 0 <= settle_ms <= 2000:
                return self._fail(action, "invalid_args", "settle_ms must be an integer 0..2000."), None
            self._tls.settle_sec = settle_ms / 1000.0
        try:
            return self._action_handlers()[action](**kw)
        finally:
            self._tls.settle_sec = None

    def _preflight(self, tool: str, args: dict[str, Any]) -> str | None:
        kw, err = self._normalize_args(tool, args)
        handler = self._step_handler(tool)
        if err or handler is None:
            return err
        types = _step_types(getattr(handler, "__func__", handler))
        for key, value in kw.items():
            try:
                types[key].validate_python(value, strict=True)
            except ValidationError:
                return f"Invalid {tool}.{key}."
            if isinstance(value, str) and not value.strip() and key not in ("text", "value"):
                return f"{key} cannot be blank."
            if key.endswith("coordinate") and len(value) != 2:
                return f"{key} requires [x, y]."
        settle = args.get("settle_ms")
        if settle is not None and (type(settle) is not int or not 0 <= settle <= 2000):
            return "settle_ms must be an integer 0..2000."
        for key in ("clicks", "amount", "poll_interval_ms", "timeout_ms"):
            if key in kw and kw[key] <= 0:
                return f"{key} must be positive."
        if kw.get("wait_ms", 0) < 0:
            return "wait_ms must be nonnegative."
        if kw.get("app") and kw.get("window_id"):
            return "Specify either app or window_id."
        if kw.get("tree_change") and any(kw.get(k) for k in ("text", "text_gone", "visual_change", "abort_on")):
            return "tree_change requires a separate wait."
        selector = any(kw.get(k) for k in ("element", "name", "role", "automation_id"))
        if tool in ("click", "hover", "set_value") and not selector and "coordinate" not in kw:
            return f"{tool} requires a target."
        if selector and "coordinate" in kw:
            return "Choose an element or coordinates."
        if tool == "drag" and any(
            (f"{end}_element" in kw) == (f"{end}_coordinate" in kw) for end in ("from", "to")
        ):
            return "Specify one start and one end for drag."
        if tool == "file_dialog" and not kw["text"].strip():
            return "A file path is required."
        if tool == "type_text" and not kw["text"] and not (kw.get("clear_first") or kw.get("press_enter")):
            return "Empty typing action."
        if tool == "press_key":
            self.safety.check_shortcut(kw["keys"])
        elif tool == "launch_app":
            self.safety.check_window_allowed(Path(kw["program"]).name, kw.get("app_hint", ""))
            self.safety.check_text_input(" ".join([kw["program"], *kw.get("args", [])]))
        elif tool in ("file_dialog", "type_text", "set_value"):
            self.safety.check_text_input(kw["value"] if tool == "set_value" else kw["text"])
        return None

    def _validate_steps(
        self, steps: list[Any], offset: int = 0
    ) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any] | None]:
        """Check every step before any input is sent; return (normalized steps, first error entry)."""
        parsed: list[tuple[str, dict[str, Any]]] = []
        for idx, raw_step in enumerate(steps, start=offset):
            step = raw_step.model_dump() if isinstance(raw_step, BatchStep) else raw_step
            err: str | None = None
            tool: Any = None
            args: dict[str, Any] = {}
            if not isinstance(step, dict):
                err = "Each step must be an object with 'tool' and optional 'args'."
            else:
                tool = step.get("tool")
                raw_args = step.get("args")
                if raw_args is not None and not isinstance(raw_args, dict):
                    err = "step['args'] must be a JSON object."
                else:
                    args = dict(raw_args or {})
                    if tool == "act":
                        tool = args.pop("action", None)
                    try:
                        err = self._preflight(str(tool), args)
                    except SafetyViolation as exc:
                        return parsed, {"step": idx, "tool": tool, "ok": False, "code": exc.code, "message": exc.message}
            if err:
                return parsed, {"step": idx, "tool": tool, "ok": False, "code": "invalid_args", "message": err}
            parsed.append((str(tool), args))
        return parsed, None

    def _checkpoint(self, window_id: str | None = None, app: str | None = None) -> ActionResult:
        """Observe locally without advancing the model's diff baseline or expiring its handles."""
        try:
            wid = self._resolve_window_id(app=app, window_id=window_id)
            view = self.backend.capture(store=SnapshotStore(), window_id=wid, mode="ax", max_elements=DEFAULT_MAX_ELEMENTS)
        except (SafetyViolation, SnapshotResolutionError) as exc:
            return self._fail("capture", exc.code, exc.message)
        if not view.ok or not view.window or view.window.window_id != wid:
            return self._fail("capture", view.code or "observation_required", "Checkpoint could not verify the target.")
        self.safety.record_capture()
        return ActionResult(ok=True, action="capture", effect="confirmed", verified=True,
                            message="Observed.", details={"window": {"window_id": wid}})

    def _run_one_step(
        self, idx: int, tool: str, args: dict[str, Any], inferred_win: str | None
    ) -> tuple[dict[str, Any], bool, str | None]:
        """Execute one validated batch step (no per-step capture); return (result entry, ok, inferred window)."""
        args = dict(args)
        args["capture_after"] = False  # the batch observes once at the end
        has_explicit_target = any(
            args.get(k) is not None for k in ("window_id", "app", "element", "from_element", "to_element", "snapshot_id")
        )
        if inferred_win is not None and not has_explicit_target and tool != "launch_app":
            args["window_id"] = inferred_win
        elif inferred_win is None:
            if args.get("window_id"):
                inferred_win = args["window_id"]
            elif isinstance(args.get("element"), str):
                inferred_win = self._window_id_from_element(args["element"], None)
            elif isinstance(args.get("from_element"), str) or isinstance(args.get("to_element"), str):
                inferred_win = self._window_id_from_element(args.get("from_element") or args.get("to_element"), None)
            elif args.get("coordinate_space") == "image" or args.get("snapshot_id"):
                inferred_win = self._window_id_from_element(None, None, "image", args.get("snapshot_id"))

        self._tls.last_window_id = None
        try:
            if tool in ("focus_window", "capture"):
                args.pop("capture_after", None)
                handler = self.focus_window if tool == "focus_window" else self._checkpoint
                res = handler(**self._normalize_args(tool, args)[0])
            elif tool == "launch_app":
                res, _ = self.launch_app(**self._normalize_args(tool, args)[0])
            elif tool == "wait_for":
                res, _ = self.wait_for(**self._normalize_args(tool, args)[0])
            else:
                res, _ = self.act(tool, args)
        except TypeError as exc:
            res = self._fail(tool, "invalid_args", str(exc))

        if res.ok and isinstance(res.details.get("window"), dict) and (tool in ("launch_app", "focus_window") or inferred_win is None):
            inferred_win = res.details["window"].get("window_id") or inferred_win
        elif res.ok and inferred_win is None:
            inferred_win = getattr(self._tls, "last_window_id", None) or inferred_win

        if res.ok:
            entry: dict[str, Any] = {
                "step": idx,
                "tool": tool,
                "ok": True,
                "effect": res.effect,
                "verified": res.verified,
            }
            if not res.verified:
                entry["message"] = res.message
            if res.details:
                details = dict(res.details)
                if isinstance(details.get("window"), dict) and details["window"].get("window_id"):
                    details["window"] = {"window_id": details["window"]["window_id"]}
                entry["details"] = details
        else:
            entry = _with_recovery({"step": idx, "tool": tool, **res.model_dump(exclude_none=True)})
        return entry, res.ok, inferred_win

    def _finish_batch(
        self,
        summary: dict[str, Any],
        inferred_win: str | None,
        observe_after: bool,
        capture_mode: CaptureMode,
        query: str | None,
    ) -> CallToolResult:
        final_cap: CaptureResult | None = None
        if observe_after and inferred_win is not None:
            if query is None:
                final_cap = self._observe_after_action(inferred_win, capture_mode)
            else:
                final_cap = self.capture(window_id=inferred_win, mode=capture_mode, query=query)
        if final_cap is not None:
            summary["observation"] = _format_capture_payload(final_cap, self.sent_windows)
        content: list[TextContent | ImageContent] = []
        _append_capture_image(content, final_cap, summary.get("observation") if final_cap is not None else None)
        content.insert(0, _json_text(summary))
        return CallToolResult(content=content, isError=False)

    def run_steps(
        self,
        steps: list[BatchStep | dict[str, Any]] | None = None,
        observe_after: bool = True,
        window_id: str | None = None,
        capture_mode: CaptureMode = "ax",
        query: str | None = None,
        plan_file: str | None = None,
        ledger_file: str | None = None,
        checkpoint_every: int = 4,
        resolve_pending: str | None = None,
    ) -> CallToolResult:
        """Execute a validated step sequence, stopping on first failure, with one observation at the end.

        With plan_file + ledger_file, runs a long JSON plan instead (see run_plan).
        """
        if plan_file is not None:
            return self.run_plan(
                plan_file, ledger_file, window_id, observe_after, capture_mode, query, checkpoint_every, resolve_pending
            )
        if not steps:
            return CallToolResult(
                content=[_json_text({"ok": False, "code": "invalid_args", "message": "steps cannot be empty."})]
            )
        if len(steps) > MAX_BATCH_STEPS:
            message = f"Maximum {MAX_BATCH_STEPS} steps per batch; use plan_file for longer sequences."
            return CallToolResult(content=[_json_text({"ok": False, "code": "invalid_args", "message": message})])

        parsed, error = self._validate_steps(list(steps))
        if error is not None:
            summary = {
                "ok": False,
                "completed_steps": 0,
                "attempted_steps": 0,
                "total_steps": len(steps),
                "stopped_at": error["step"],
                "message": "Batch rejected before any input was sent.",
                "results": [_with_recovery(error)],
            }
            return CallToolResult(content=[_json_text(summary)], isError=False)

        results: list[dict[str, Any]] = []
        inferred_win = window_id
        stopped_at: int | None = None
        for idx, (tool, args) in enumerate(parsed):
            entry, ok, inferred_win = self._run_one_step(idx, tool, args, inferred_win)
            results.append(entry)
            if not ok:
                stopped_at = idx
                break

        summary: dict[str, Any] = {
            "ok": stopped_at is None,
            "completed_steps": len(results) if stopped_at is None else stopped_at,
            "attempted_steps": len(results),
            "total_steps": len(steps),
            "stopped_at": stopped_at,
            "results": results,
        }
        return self._finish_batch(summary, inferred_win, observe_after, capture_mode, query)

    @staticmethod
    def _write_ledger(path: Path, ledger: dict[str, Any]) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(ledger), encoding="utf-8")
        os.replace(tmp, path)  # atomic: a crash never leaves a half-written ledger

    def run_plan(
        self,
        plan_file: str,
        ledger_file: str | None,
        window_id: str | None = None,
        observe_after: bool = True,
        capture_mode: CaptureMode = "ax",
        query: str | None = None,
        checkpoint_every: int = 4,
        resolve_pending: str | None = None,
    ) -> CallToolResult:
        """Run a long JSON plan (array of steps) in checkpointed chunks, recording progress in a ledger.

        Each call runs up to checkpoint_every * 15 steps, then returns an observation; call again with the
        same files to continue. A step that was started but never confirmed (crash/cancel) is never
        replayed automatically: resolve_pending='landed' or 'none' decides after inspecting the app.
        """

        def _reply(payload: dict[str, Any]) -> CallToolResult:
            return CallToolResult(content=[_json_text(_with_recovery(payload))], isError=False)

        if not ledger_file:
            return _reply({"ok": False, "code": "invalid_args", "message": "plan_file requires ledger_file."})
        if not isinstance(checkpoint_every, int) or isinstance(checkpoint_every, bool) or not 1 <= checkpoint_every <= 20:
            return _reply({"ok": False, "code": "invalid_args", "message": "checkpoint_every must be 1..20."})
        plan_path, ledger_path = Path(plan_file), Path(ledger_file)
        try:
            raw = plan_path.read_bytes()
            if len(raw) > 2_000_000:
                return _reply({"ok": False, "code": "invalid_args", "message": "plan_file is larger than 2 MB."})
            plan = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError) as exc:
            return _reply({"ok": False, "code": "invalid_args", "message": f"Cannot read plan_file: {exc}"})
        if not isinstance(plan, list) or not plan or len(plan) > MAX_PLAN_STEPS:
            message = f"plan_file must be a JSON array of 1..{MAX_PLAN_STEPS} steps."
            return _reply({"ok": False, "code": "invalid_args", "message": message})
        sha = hashlib.sha256(raw).hexdigest()

        try:
            ledger = json.loads(ledger_path.read_text(encoding="utf-8")) if ledger_path.exists() else None
        except (OSError, ValueError) as exc:
            return _reply({"ok": False, "code": "invalid_args", "message": f"Cannot read ledger_file: {exc}"})
        if ledger is None:
            ledger = {"plan_sha256": sha, "next": 0, "pending": None, "window_id": window_id}
        elif not isinstance(ledger, dict) or ledger.get("plan_sha256") != sha:
            return _reply({"ok": False, "code": "ledger_mismatch", "message": "ledger_file belongs to a different plan."})

        position, pending = ledger.get("next"), ledger.get("pending")
        if type(position) is not int or not 0 <= position <= len(plan) or (
            pending is not None and (type(pending) is not int or pending != position or pending >= len(plan))
        ):
            return _reply({"ok": False, "code": "invalid_args", "message": "Invalid ledger position."})

        if pending is not None:
            if resolve_pending == "landed":
                ledger["next"] = pending + 1
            elif resolve_pending == "none":
                ledger["next"] = pending
            else:
                return _reply(
                    {
                        "ok": False,
                        "code": "plan_step_unconfirmed",
                        "message": f"Step {pending} was started but its outcome was never recorded.",
                        "pending_step": pending,
                    }
                )
            ledger["pending"] = None

        start = ledger["next"]
        parsed, error = self._validate_steps(plan[start:], offset=start)
        if error is not None:
            message = f"Plan rejected before any input: step {error['step']}: {error['message']}"
            return _reply({"ok": False, "code": error["code"], "message": message})

        try:
            self._write_ledger(ledger_path, ledger)
        except OSError as exc:
            return _reply({"ok": False, "code": "invalid_args", "message": f"Cannot write ledger_file: {exc}"})

        inferred_win = window_id or ledger.get("window_id")
        budget = checkpoint_every * MAX_BATCH_STEPS
        ran = 0
        failure: dict[str, Any] | None = None
        for offset, (tool, args) in enumerate(parsed[:budget]):
            idx = start + offset
            # Checkpoint before marking input pending. Intermediate AX stays local.
            if tool != "capture" and self.safety.mutations_since_capture and (
                (offset and offset % MAX_BATCH_STEPS == 0)
                or self.safety.mutations_since_capture >= self.safety.config.max_mutations_without_capture
            ):
                checkpoint_win = inferred_win or args.get("window_id")
                if not checkpoint_win:
                    failure = {"step": idx, "code": "observation_required", "message": "No checkpoint window."}
                    break
                view = self._checkpoint(window_id=checkpoint_win)
                if not view.ok:
                    failure = {"step": idx, "code": view.code or "observation_required",
                               "message": "Checkpoint could not verify the target window."}
                    break
            ledger["pending"] = idx
            self._write_ledger(ledger_path, ledger)
            entry, ok, inferred_win = self._run_one_step(idx, tool, args, inferred_win)
            ledger["pending"] = None
            ledger["window_id"] = inferred_win
            ran += 1
            if not ok:
                failure = entry
                self._write_ledger(ledger_path, ledger)
                break
            ledger["next"] = idx + 1
            self._write_ledger(ledger_path, ledger)

        done = ledger["next"] >= len(plan)
        summary: dict[str, Any] = {
            "ok": failure is None,
            "plan_steps": len(plan),
            "ran_this_call": ran,
            "next_step": ledger["next"],
            "done": done,
        }
        if failure is not None:
            summary["failed"] = failure
            summary["message"] = "Stopped at a failed step; fix the cause, then call again to retry from next_step."
        elif not done:
            summary["message"] = (
                "Checkpoint: check the observation, then call run_steps again with the same plan_file and ledger_file."
            )
        return self._finish_batch(summary, inferred_win, observe_after, capture_mode, query)


def create_server(
    backend: DesktopBackend | None = None,
    safety: SafetyGuard | None = None,
    store: SnapshotStore | None = None,
) -> tuple[MCPServer, DesktopRuntime]:
    """Build and register all System Operator MCP tools on an MCPServer instance."""
    runtime = DesktopRuntime(backend=backend, safety=safety, store=store)
    mcp = MCPServer(
        name="system-operator",
        version=__version__,
        instructions=SERVER_INSTRUCTIONS,
    )

    timings = _TimingLog()

    def timed(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            t0 = time.perf_counter()
            result = fn(*args, **kwargs)
            ok, code = _outcome(result)
            timings.record(fn.__name__, kwargs.get("action"), ok, code, t0, time.perf_counter())
            return result

        return wrapper

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    @mcp.tool(annotations=read_only)
    @timed
    def health_check() -> dict[str, Any]:
        """Check desktop session, UI Automation, DPI and safety limits."""
        return runtime.health_check()

    @mcp.tool(annotations=read_only)
    @timed
    def list_apps() -> dict[str, Any]:
        """List running apps that have visible windows."""
        return runtime.list_apps()

    @mcp.tool(annotations=read_only)
    @timed
    def list_windows(app: str | None = None, include_minimized: bool = False) -> dict[str, Any]:
        """List windows (window_id, app, title, bounds, foreground)."""
        return runtime.list_windows(app=app, include_minimized=include_minimized)

    @mcp.tool(annotations=read_only)
    @timed
    def capture(
        app: str | None = None,
        window_id: str | None = None,
        mode: CaptureMode = "ax",
        query: str | None = None,
        max_elements: int = DEFAULT_MAX_ELEMENTS,
        max_depth: int = 18,
        since: str | None = None,
        region: list[int] | None = None,
        include_offscreen: bool = False,
        ocr: bool = False,
    ) -> CallToolResult:
        """Read a window. mode: ax=element list, som=list+screenshot, vision=screenshot. query filters elements (a matching group also lists its children); since='latest' returns only changes; region=[x,y,w,h] zooms (som/vision); ocr=True adds text lines read from pixels (image coords) without sending the image."""
        return _capture_to_tool_result(
            runtime.capture(
                app=app,
                window_id=window_id,
                mode=mode,
                query=query,
                max_elements=max_elements,
                max_depth=max_depth,
                since=since,
                region=region,
                include_offscreen=include_offscreen,
                ocr=ocr,
            ),
            runtime.sent_windows,
        )

    @mcp.tool(annotations=mutating)
    @timed
    def act(
        action: ActAction,
        element: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        coordinate: list[int] | None = None,
        coordinate_space: CoordinateSpace | None = None,
        snapshot_id: str | None = None,
        text: str | None = None,
        keys: str | None = None,
        clear_first: bool | None = None,
        press_enter: bool | None = None,
        button: MouseButton | None = None,
        clicks: int | None = None,
        direction: ScrollDirection | None = None,
        amount: int | None = None,
        until_text: str | None = None,
        to_element: str | None = None,
        to_coordinate: list[int] | None = None,
        delivery_mode: DeliveryMode | None = None,
        bring_to_front: bool | None = None,
        capture_after: bool | None = None,
        capture_mode: CaptureMode | None = None,
        settle_ms: int | None = None,
    ) -> CallToolResult:
        """Target an element handle, name/automation_id/role in a window, or [x,y] (image pixels need a screenshot).
        Background first. Use text for typing, set_value or a full file_dialog path. Drag to to_element/to_coordinate.
        Read capture_after before recapturing. Set capture_after=false to skip or settle_ms=0..2000 to adjust delay."""
        res, fu = runtime.act(
            action,
            {
                "element": element,
                "name": name,
                "automation_id": automation_id,
                "role": role,
                "window_id": window_id,
                "app": app,
                "coordinate": coordinate,
                "coordinate_space": coordinate_space,
                "snapshot_id": snapshot_id,
                "text": text,
                "keys": keys,
                "clear_first": clear_first,
                "press_enter": press_enter,
                "button": button,
                "clicks": clicks,
                "direction": direction,
                "amount": amount,
                "until_text": until_text,
                "to_element": to_element,
                "to_coordinate": to_coordinate,
                "delivery_mode": delivery_mode,
                "bring_to_front": bring_to_front,
                "capture_after": capture_after,
                "capture_mode": capture_mode,
                "settle_ms": settle_ms,
            },
        )
        return _action_to_tool_result(res, fu, runtime.sent_windows)

    @mcp.tool(annotations=mutating)
    @timed
    def focus_window(
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> dict[str, Any]:
        """Resolve a window; raise_window=True brings it to the foreground."""
        return runtime.focus_window(app=app, window_id=window_id, raise_window=raise_window).model_dump(
            exclude_none=True
        )

    @mcp.tool(annotations=mutating)
    @timed
    def launch_app(
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
        capture_after: bool | None = None,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Launch an app (stays in background) and return its window plus an element capture."""
        res, fu = runtime.launch_app(
            program=program,
            args=args,
            app_hint=app_hint,
            wait_ms=wait_ms,
            keep_background=keep_background,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu, runtime.sent_windows)

    @mcp.tool(annotations=read_only)
    @timed
    def wait_for(
        window_id: str | None = None,
        app: str | None = None,
        text: str | None = None,
        text_gone: str | None = None,
        visual_change: bool = False,
        tree_change: bool = False,
        abort_on: str | None = None,
        timeout_ms: int = 5000,
        poll_interval_ms: int = 500,
    ) -> CallToolResult:
        """Wait (max 300s) until text appears, text_gone disappears, pixels change, or (tree_change=True) the element list changes. abort_on='Failed,Cancelled' stops early on failure labels. Returns capture_after with what changed."""
        res, fu = runtime.wait_for(
            window_id=window_id,
            app=app,
            text=text,
            text_gone=text_gone,
            visual_change=visual_change,
            tree_change=tree_change,
            abort_on=abort_on,
            timeout_ms=timeout_ms,
            poll_interval_ms=poll_interval_ms,
        )
        return _action_to_tool_result(res, fu, runtime.sent_windows)

    @mcp.tool(annotations=mutating)
    @timed
    def run_steps(
        steps: list[BatchStep] = [],  # noqa: B006 - plain array schema; empty only with plan_file
        observe_after: bool = True,
        window_id: str | None = None,
        capture_mode: CaptureMode = "ax",
        query: str | None = None,
        plan_file: str | None = None,
        ledger_file: str | None = None,
        checkpoint_every: int = 4,
        resolve_pending: Literal["landed", "none"] | None = None,
    ) -> CallToolResult:
        """Run up to 15 steps in one call (all validated before any input), stopping at the first failure, then observe once.
        Steps use {tool, args}. Use act actions, launch_app, focus_window, local AX capture or wait_for (text/text_gone).
        Only the final view is returned. Use observe_after=false if unnecessary.
        Long jobs: write the steps (JSON array) to plan_file and pass ledger_file; each call runs checkpoint_every*15 steps and resumes from the ledger."""
        return runtime.run_steps(
            steps=steps,
            observe_after=observe_after,
            window_id=window_id,
            capture_mode=capture_mode,
            query=query,
            plan_file=plan_file,
            ledger_file=ledger_file,
            checkpoint_every=checkpoint_every,
            resolve_pending=resolve_pending,
        )

    return mcp, runtime
