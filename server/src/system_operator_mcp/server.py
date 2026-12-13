"""MCP server definition and runtime orchestration for System Operator."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Callable

from mcp.server import MCPServer
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations

from .backends import get_default_backend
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
    "System Operator desktop GUI driver. Route CLI/file/data work to native terminal/file tools "
    "and web page DOM work to browser tools first. Use these tools ONLY for native desktop apps. "
    "Workflow: 1) capture(mode='ax') first (stay in mode='ax' on text-only models); 2) act with "
    "opaque snapshot_id:N handles in delivery_mode='background'; 3) verify via read-back or fresh "
    "capture() at checkpoints; 4) climb to pixel or delivery_mode='foreground' only on explicit escalation signal."
)


def _json_text(payload: Any) -> TextContent:
    return TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))


def _format_capture_payload(cap: CaptureResult) -> dict[str, Any]:
    """Serialize CaptureResult into a token-lean dict using compact element lines."""
    data = cap.model_dump(exclude_none=True, exclude={"elements"})
    if not cap.popups:
        data.pop("popups", None)
    if not cap.image_base64:
        data.pop("image_mime_type", None)
    data["elements"] = [el.to_compact_line() for el in cap.elements]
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


def _capture_to_tool_result(cap: CaptureResult) -> CallToolResult:
    data = _format_capture_payload(cap)
    content: list[TextContent | ImageContent] = []
    _append_capture_image(content, cap, data)
    content.insert(0, _json_text(data))
    return CallToolResult(content=content, isError=False)


def _action_to_tool_result(
    res: ActionResult,
    follow_up: CaptureResult | None = None,
) -> CallToolResult:
    payload = res.model_dump(exclude_none=True)
    if follow_up is not None:
        payload["capture_after"] = _format_capture_payload(follow_up)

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

    def health_check(self) -> dict[str, Any]:
        info = self.backend.health_check()
        info["safety"] = {
            "allow_sensitive_apps": self.safety.config.allow_sensitive_apps,
            "max_mutations_without_capture": self.safety.config.max_mutations_without_capture,
            "max_total_actions": self.safety.config.max_total_actions,
            "max_consecutive_noops": self.safety.config.max_consecutive_noops,
            "total_actions": self.safety.total_actions,
            "mutations_since_capture": self.safety.mutations_since_capture,
        }
        return info

    def list_apps(self) -> dict[str, Any]:
        apps = self.backend.list_apps()
        if not apps and hasattr(self.backend, "unsupported_details"):
            return self.backend.unsupported_details()
        return {
            "ok": True,
            "count": len(apps),
            "apps": [a.model_dump() for a in apps],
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
            "windows": [w.model_dump() for w in wins],
        }

    def capture(
        self,
        app: str | None = None,
        window_id: str | None = None,
        mode: CaptureMode = "ax",
        query: str | None = None,
        max_elements: int = 120,
        max_depth: int = 18,
        since: str | None = None,
        region: list[int] | None = None,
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
        )
        if cap.ok:
            self.safety.record_capture()
        return cap

    def _run_mutation(
        self,
        action_name: str,
        target_key: str,
        fn: Callable[[], ActionResult],
        precheck: Callable[[], None] | None = None,
        capture_after: bool = False,
        capture_window_id: str | None | Callable[[], str | None] = None,
        capture_mode: CaptureMode = "ax",
    ) -> tuple[ActionResult, CaptureResult | None]:
        try:
            if precheck is not None:
                precheck()
            self.safety.before_mutation(target_key)
            res = fn()
        except SafetyViolation as exc:
            res = ActionResult(
                ok=False,
                action=action_name,
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )
        except SnapshotResolutionError as exc:
            res = ActionResult(
                ok=False,
                action=action_name,
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )

        self.safety.record_effect(target_key, res.effect)

        resolved_cap_win = capture_window_id() if callable(capture_window_id) else capture_window_id
        self._tls.last_window_id = resolved_cap_win

        follow_up: CaptureResult | None = None
        if capture_after and res.ok:
            follow_up = self.capture(window_id=resolved_cap_win, mode=capture_mode)
        return res, follow_up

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
        if rec is None:
            cap = _lookup_capture(None, 200)
            matches = self._match_elements(cap.elements, name=name, automation_id=automation_id, role=role)
        else:
            matches = self._match_elements(rec.elements_list, name=name, automation_id=automation_id, role=role)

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

        target_key = f"hover:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{delivery_mode}"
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
        capture_after: bool = False,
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

        target_key = f"click:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{button}:{clicks}:{delivery_mode}"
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
        capture_after: bool = False,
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

        target_key = f"set_value:{element or name or automation_id or app or resolved_win_box[0]}:{delivery_mode}"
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
        capture_after: bool = False,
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

        target_key = f"type_text:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{delivery_mode}"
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
        capture_after: bool = False,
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
        target_key = f"press_key:{keys.lower()}:{element or name or automation_id or app or resolved_win_box[0] or 'fg'}:{mode_key}"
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
        capture_after: bool = False,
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

        target_key = f"scroll:{element or name or automation_id or coordinate or app or resolved_win_box[0] or 'fg'}:{direction}:{delivery_mode}"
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
        capture_after: bool = False,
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

        target_key = f"drag:{from_element or from_coordinate}->{to_element or to_coordinate}:{delivery_mode}"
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
        if raise_window:
            self.safety.record_effect(target_key, res.effect)
        return res

    def launch_app(
        self,
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
        capture_after: bool = False,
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
        self.safety.record_effect(target_key, res.effect)
        follow_up: CaptureResult | None = None
        if capture_after and res.ok:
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
        timeout_ms: int = 5000,
        poll_interval_ms: int = 500,
    ) -> ActionResult:
        try:
            return self.backend.wait_for(
                store=self.store,
                window_id=window_id,
                app=app,
                text=text,
                text_gone=text_gone,
                visual_change=visual_change,
                timeout_ms=timeout_ms,
                poll_interval_ms=poll_interval_ms,
            )
        except (SafetyViolation, SnapshotResolutionError) as exc:
            return ActionResult(
                ok=False,
                action="wait_for",
                code=exc.code,
                effect="suspected_noop",
                message=exc.message,
            )

    def run_steps(
        self,
        steps: list[BatchStep | dict[str, Any]],
        observe_after: bool = True,
        window_id: str | None = None,
        capture_mode: CaptureMode = "ax",
        query: str | None = None,
    ) -> CallToolResult:
        """Execute deterministic action sequence, stopping on first failure, with optional final capture."""
        if not steps:
            return CallToolResult(
                content=[_json_text({"ok": False, "code": "invalid_args", "message": "steps cannot be empty."})]
            )
        if len(steps) > 15:
            return CallToolResult(
                content=[_json_text({"ok": False, "code": "invalid_args", "message": "Maximum 15 steps per batch."})]
            )

        results: list[dict[str, Any]] = []
        inferred_win = window_id
        all_ok = True
        stopped_at: int | None = None

        dispatch: dict[str, Callable[..., tuple[ActionResult, CaptureResult | None]]] = {
            "launch_app": self.launch_app,
            "hover": self.hover,
            "click": self.click,
            "set_value": self.set_value,
            "type_text": self.type_text,
            "press_key": self.press_key,
            "scroll": self.scroll,
            "drag": self.drag,
        }

        for idx, raw_step in enumerate(steps):
            step = raw_step.model_dump() if isinstance(raw_step, BatchStep) else raw_step
            if not isinstance(step, dict):
                results.append(
                    {
                        "step": idx,
                        "tool": None,
                        "ok": False,
                        "code": "invalid_args",
                        "message": "Each step must be an object with 'tool' and optional 'args'.",
                    }
                )
                all_ok = False
                stopped_at = idx
                break

            tool_name = step.get("tool")
            raw_args = step.get("args")
            if raw_args is not None and not isinstance(raw_args, dict):
                results.append(
                    {
                        "step": idx,
                        "tool": tool_name,
                        "ok": False,
                        "code": "invalid_args",
                        "message": "step['args'] must be a JSON object.",
                    }
                )
                all_ok = False
                stopped_at = idx
                break

            args = dict(raw_args or {})
            args.pop("capture_after", None)
            has_explicit_target = any(
                args.get(k) is not None
                for k in ("window_id", "app", "element", "from_element", "to_element", "snapshot_id")
            )
            if inferred_win is not None and not has_explicit_target and tool_name != "launch_app":
                args["window_id"] = inferred_win
            elif inferred_win is None:
                if args.get("window_id"):
                    inferred_win = args["window_id"]
                elif isinstance(args.get("element"), str):
                    inferred_win = self._window_id_from_element(args["element"], None)
                elif isinstance(args.get("from_element"), str) or isinstance(args.get("to_element"), str):
                    inferred_win = self._window_id_from_element(
                        args.get("from_element") or args.get("to_element"), None
                    )
                elif args.get("coordinate_space") == "image" or args.get("snapshot_id"):
                    inferred_win = self._window_id_from_element(None, None, "image", args.get("snapshot_id"))

            if tool_name == "wait_for":
                try:
                    res = self.wait_for(**args)
                except TypeError as exc:
                    res = ActionResult(
                        ok=False,
                        action="wait_for",
                        code="invalid_args",
                        effect="suspected_noop",
                        message=str(exc),
                    )
                if res.ok and inferred_win is None and isinstance(res.details.get("window"), dict):
                    inferred_win = res.details["window"].get("window_id")
                results.append({"step": idx, "tool": tool_name, **res.model_dump(exclude_none=True)})
                if not res.ok:
                    all_ok = False
                    stopped_at = idx
                    break
                continue

            handler = dispatch.get(str(tool_name))
            if handler is None:
                results.append(
                    {
                        "step": idx,
                        "tool": tool_name,
                        "ok": False,
                        "code": "invalid_args",
                        "message": f"Unsupported batch step tool '{tool_name}'.",
                    }
                )
                all_ok = False
                stopped_at = idx
                break

            self._tls.last_window_id = None
            try:
                res, _ = handler(**args)
            except TypeError as exc:
                res = ActionResult(
                    ok=False,
                    action=str(tool_name),
                    code="invalid_args",
                    effect="suspected_noop",
                    message=str(exc),
                )

            if res.ok and tool_name == "launch_app" and isinstance(res.details.get("window"), dict):
                inferred_win = res.details["window"].get("window_id") or inferred_win
            elif res.ok and inferred_win is None:
                last_wid = getattr(self._tls, "last_window_id", None)
                if last_wid:
                    inferred_win = last_wid

            if res.ok:
                step_entry: dict[str, Any] = {
                    "step": idx,
                    "tool": tool_name,
                    "ok": True,
                    "effect": res.effect,
                    "verified": res.verified,
                    "message": res.message,
                }
                if res.details:
                    step_entry["details"] = res.details
                results.append(step_entry)
            else:
                results.append({"step": idx, "tool": tool_name, **res.model_dump(exclude_none=True)})
                all_ok = False
                stopped_at = idx
                break

        final_cap: CaptureResult | None = None
        if observe_after and inferred_win is not None:
            final_cap = self.capture(window_id=inferred_win, mode=capture_mode, query=query)

        summary: dict[str, Any] = {
            "ok": all_ok,
            "completed_steps": len(results),
            "total_steps": len(steps),
            "stopped_at": stopped_at,
            "results": results,
        }
        if final_cap is not None:
            summary["observation"] = _format_capture_payload(final_cap)

        content: list[TextContent | ImageContent] = []
        _append_capture_image(content, final_cap, summary.get("observation") if final_cap is not None else None)
        content.insert(0, _json_text(summary))
        return CallToolResult(content=content, isError=False)


def create_server(
    backend: DesktopBackend | None = None,
    safety: SafetyGuard | None = None,
    store: SnapshotStore | None = None,
) -> tuple[MCPServer, DesktopRuntime]:
    """Build and register all System Operator MCP tools on an MCPServer instance."""
    runtime = DesktopRuntime(backend=backend, safety=safety, store=store)
    mcp = MCPServer(
        name="system-operator",
        version="1.0.0",
        instructions=SERVER_INSTRUCTIONS,
    )

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
    mutating = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)

    @mcp.tool(annotations=read_only)
    def health_check() -> dict[str, Any]:
        """Verify desktop session readiness, UI Automation COM, display DPI, and safety limits."""
        return runtime.health_check()

    @mcp.tool(annotations=read_only)
    def list_apps() -> dict[str, Any]:
        """List running desktop applications with visible windows."""
        return runtime.list_apps()

    @mcp.tool(annotations=read_only)
    def list_windows(app: str | None = None, include_minimized: bool = False) -> dict[str, Any]:
        """List open desktop windows with window_id, pid, bounds, elevation, and foreground state."""
        return runtime.list_windows(app=app, include_minimized=include_minimized)

    @mcp.tool(annotations=read_only)
    def capture(
        app: str | None = None,
        window_id: str | None = None,
        mode: CaptureMode = "ax",
        query: str | None = None,
        max_elements: int = 120,
        max_depth: int = 18,
        since: str | None = None,
        region: list[int] | None = None,
    ) -> CallToolResult:
        """Capture accessibility tree ('ax'), tree+screenshot ('som'), or screenshot ('vision'). Optional region=[x,y,w,h] zooms a sub-area."""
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
            )
        )

    @mcp.tool(annotations=mutating)
    def hover(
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
    ) -> CallToolResult:
        """Move pointer over an element handle, name/automation_id, or coordinate (screen or image space)."""
        res, fu = runtime.hover(
            element=element,
            coordinate=coordinate,
            coordinate_space=coordinate_space,
            snapshot_id=snapshot_id,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def click(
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
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Click an element handle ('s1:4'), name/automation_id inside window/app, or coordinate [x, y]. Defaults to background."""
        res, fu = runtime.click(
            element=element,
            coordinate=coordinate,
            coordinate_space=coordinate_space,
            snapshot_id=snapshot_id,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            button=button,
            clicks=clicks,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def set_value(
        value: str,
        element: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode = "background",
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Set a control value directly in background via UIA ValuePattern / Win32 WM_SETTEXT with read-back."""
        res, fu = runtime.set_value(
            value=value,
            element=element,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            delivery_mode=delivery_mode,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def type_text(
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
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Type text into an element handle, name/automation_id, or target window."""
        res, fu = runtime.type_text(
            text=text,
            element=element,
            coordinate=coordinate,
            coordinate_space=coordinate_space,
            snapshot_id=snapshot_id,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            clear_first=clear_first,
            press_enter=press_enter,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def press_key(
        keys: str,
        element: str | None = None,
        window_id: str | None = None,
        app: str | None = None,
        name: str | None = None,
        automation_id: str | None = None,
        role: str | None = None,
        delivery_mode: DeliveryMode | None = None,
        bring_to_front: bool = False,
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Press a key or chord (e.g. 'ctrl+s', 'enter', 'escape'). Tries background then foreground unless delivery_mode is pinned."""
        res, fu = runtime.press_key(
            keys=keys,
            element=element,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def scroll(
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
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Scroll a container or coordinates, optionally stopping early once until_text appears or scroll boundary is hit."""
        res, fu = runtime.scroll(
            direction=direction,
            amount=amount,
            element=element,
            coordinate=coordinate,
            coordinate_space=coordinate_space,
            snapshot_id=snapshot_id,
            window_id=window_id,
            app=app,
            name=name,
            automation_id=automation_id,
            role=role,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            until_text=until_text,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def drag(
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
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Drag from one element/coordinate to another (screen or image space)."""
        res, fu = runtime.drag(
            from_element=from_element,
            to_element=to_element,
            from_coordinate=from_coordinate,
            to_coordinate=to_coordinate,
            coordinate_space=coordinate_space,
            snapshot_id=snapshot_id,
            window_id=window_id,
            app=app,
            delivery_mode=delivery_mode,
            bring_to_front=bring_to_front,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=mutating)
    def focus_window(
        app: str | None = None,
        window_id: str | None = None,
        raise_window: bool = False,
    ) -> dict[str, Any]:
        """Resolve a window target; only raises it to foreground if raise_window=True."""
        return runtime.focus_window(app=app, window_id=window_id, raise_window=raise_window).model_dump(
            exclude_none=True
        )

    @mcp.tool(annotations=mutating)
    def launch_app(
        program: str,
        args: list[str] | None = None,
        app_hint: str | None = None,
        wait_ms: int = 5000,
        keep_background: bool = True,
        capture_after: bool = False,
        capture_mode: CaptureMode = "ax",
    ) -> CallToolResult:
        """Launch a native app, keep focus in background by default, and optionally capture immediately."""
        res, fu = runtime.launch_app(
            program=program,
            args=args,
            app_hint=app_hint,
            wait_ms=wait_ms,
            keep_background=keep_background,
            capture_after=capture_after,
            capture_mode=capture_mode,
        )
        return _action_to_tool_result(res, fu)

    @mcp.tool(annotations=read_only)
    def wait_for(
        window_id: str | None = None,
        app: str | None = None,
        text: str | None = None,
        text_gone: str | None = None,
        visual_change: bool = False,
        timeout_ms: int = 5000,
        poll_interval_ms: int = 500,
    ) -> dict[str, Any]:
        """Wait up to 300s until a window/text appears (text), disappears (text_gone), or pixels change (visual_change=True)."""
        return runtime.wait_for(
            window_id=window_id,
            app=app,
            text=text,
            text_gone=text_gone,
            visual_change=visual_change,
            timeout_ms=timeout_ms,
            poll_interval_ms=poll_interval_ms,
        ).model_dump(exclude_none=True)

    @mcp.tool(annotations=mutating)
    def run_steps(
        steps: list[BatchStep],
        observe_after: bool = True,
        window_id: str | None = None,
        capture_mode: CaptureMode = "ax",
        query: str | None = None,
    ) -> CallToolResult:
        """Execute launch_app + name/handle actions in one round-trip, stopping at first error, with optional filtered observation."""
        return runtime.run_steps(
            steps=steps,
            observe_after=observe_after,
            window_id=window_id,
            capture_mode=capture_mode,
            query=query,
        )

    return mcp, runtime
