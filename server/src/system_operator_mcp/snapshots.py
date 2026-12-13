"""Thread-safe snapshot store for opaque snapshot_id:N element handles."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field

from .models import ElementNode, WindowInfo


class SnapshotResolutionError(Exception):
    """Raised when an element ref cannot be resolved against a live snapshot."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class SnapshotRecord:
    """Stored snapshot for one window at one point in time."""

    snapshot_id: str
    window: WindowInfo
    created_at: float
    elements_by_ref: dict[str, ElementNode]
    elements_list: list[ElementNode]
    capture_bounds: list[int] | None = None
    image_size: list[int] | None = None
    aliases: dict[str, str] = field(default_factory=dict)
    transient: bool = False
    parent_snapshot_id: str | None = None


def _match_element_pairs(
    previous: list[ElementNode],
    current: list[ElementNode],
) -> tuple[dict[int, ElementNode], set[str]]:
    """Match elements between previous and current using runtime_id, exact signature, then ordinal bucket."""
    prev_by_rt: dict[tuple[int, ...], list[ElementNode]] = defaultdict(list)
    for el in previous:
        if el.runtime_id is not None:
            prev_by_rt[el.runtime_id].append(el)

    matched_curr_to_prev: dict[int, ElementNode] = {}
    matched_prev_refs: set[str] = set()

    for idx, el in enumerate(current):
        if el.runtime_id is not None:
            candidates = prev_by_rt.get(el.runtime_id)
            if candidates:
                old = candidates.pop(0)
                matched_curr_to_prev[idx] = old
                matched_prev_refs.add(old.ref)

    buckets: dict[tuple[str, str, str | None], list[ElementNode]] = defaultdict(list)
    for el in previous:
        if el.ref not in matched_prev_refs:
            buckets[(el.role, el.name, el.automation_id)].append(el)

    # Prefer exact signature matches inside each (role, name, automation_id) bucket
    for idx, el in enumerate(current):
        if idx in matched_curr_to_prev:
            continue
        bucket = buckets.get((el.role, el.name, el.automation_id))
        if not bucket:
            continue
        curr_sig = el.signature()
        for b_idx, old in enumerate(bucket):
            if old.signature() == curr_sig:
                bucket.pop(b_idx)
                matched_curr_to_prev[idx] = old
                matched_prev_refs.add(old.ref)
                break

    # Fall back to ordinal position within the remaining bucket items (changed state/bounds)
    for idx, el in enumerate(current):
        if idx in matched_curr_to_prev:
            continue
        bucket = buckets.get((el.role, el.name, el.automation_id))
        if bucket:
            old = bucket.pop(0)
            matched_curr_to_prev[idx] = old
            matched_prev_refs.add(old.ref)

    return matched_curr_to_prev, matched_prev_refs


class SnapshotStore:
    """Bounded LRU snapshot store that invalidates superseded window snapshots."""

    def __init__(self, max_snapshots: int = 64) -> None:
        self._lock = threading.Lock()
        self._max_snapshots = max(4, max_snapshots)
        self._counter = 0
        self._snapshots: OrderedDict[str, SnapshotRecord] = OrderedDict()
        self._latest_by_window: dict[str, str] = {}
        self._latest_image_by_window: dict[str, str] = {}
        self._latest_image_snapshot_id: str | None = None

    def next_snapshot_id(self) -> str:
        """Allocate the next monotonic snapshot identifier."""
        with self._lock:
            self._counter += 1
            return f"s{self._counter}"

    def _find_latest_image_fallback(self, window_id: str | None = None) -> str | None:
        for rec in reversed(self._snapshots.values()):
            if rec.capture_bounds and rec.image_size:
                if window_id is None or rec.window.window_id == window_id:
                    return rec.snapshot_id
        return None

    def save(
        self,
        snapshot_id: str,
        window: WindowInfo,
        elements: list[ElementNode],
        capture_bounds: list[int] | None = None,
        image_size: list[int] | None = None,
        update_element_latest: bool = True,
        since: str | None = None,
        transient: bool = False,
    ) -> SnapshotRecord | None:
        """Store a snapshot; updates latest pointers and optionally forwards since='latest' aliases."""
        with self._lock:
            prev_id = self._latest_by_window.get(window.window_id)
            prev_record = self._snapshots.get(prev_id) if prev_id else None

            aliases: dict[str, str] = {}
            if not transient and update_element_latest and since == "latest" and prev_record is not None:
                matched_curr_to_prev, _ = _match_element_pairs(prev_record.elements_list, elements)
                direct_unchanged = {
                    old.ref: el.ref
                    for idx, el in enumerate(elements)
                    if (old := matched_curr_to_prev.get(idx)) is not None and old.signature() == el.signature()
                }
                aliases.update(direct_unchanged)
                for orig_ref, prev_target_ref in prev_record.aliases.items():
                    if prev_target_ref in direct_unchanged:
                        aliases[orig_ref] = direct_unchanged[prev_target_ref]

            record = SnapshotRecord(
                snapshot_id=snapshot_id,
                window=window,
                created_at=time.monotonic(),
                elements_by_ref={el.ref: el for el in elements},
                elements_list=list(elements),
                capture_bounds=list(capture_bounds) if capture_bounds else None,
                image_size=list(image_size) if image_size else None,
                aliases=aliases,
                transient=transient,
                parent_snapshot_id=prev_id if transient else None,
            )
            self._snapshots[snapshot_id] = record
            self._snapshots.move_to_end(snapshot_id)
            if not transient and update_element_latest:
                self._latest_by_window[window.window_id] = snapshot_id
            if capture_bounds and image_size:
                self._latest_image_by_window[window.window_id] = snapshot_id
                self._latest_image_snapshot_id = snapshot_id

            while len(self._snapshots) > self._max_snapshots:
                evicted_id, evicted_rec = self._snapshots.popitem(last=False)
                evicted_wid = evicted_rec.window.window_id
                if self._latest_by_window.get(evicted_wid) == evicted_id:
                    del self._latest_by_window[evicted_wid]
                if self._latest_image_by_window.get(evicted_wid) == evicted_id:
                    fallback_win = self._find_latest_image_fallback(window_id=evicted_wid)
                    if fallback_win:
                        self._latest_image_by_window[evicted_wid] = fallback_win
                    else:
                        del self._latest_image_by_window[evicted_wid]
                if self._latest_image_snapshot_id == evicted_id:
                    self._latest_image_snapshot_id = self._find_latest_image_fallback()

            return prev_record

    def get_latest_image_snapshot_id(self, window_id: str | None = None) -> str | None:
        """Return the most recent image-bearing snapshot ID (scoped by window_id when given)."""
        with self._lock:
            if window_id is not None:
                sid = self._latest_image_by_window.get(window_id)
                return sid if sid and sid in self._snapshots else None
            sid = self._latest_image_snapshot_id
            return sid if sid and sid in self._snapshots else None

    def map_image_coordinate(
        self,
        coordinate: list[int] | list[float],
        snapshot_id: str | None = None,
        window_id: str | None = None,
    ) -> tuple[list[int], SnapshotRecord]:
        """Convert [x, y] in a captured screenshot into physical screen coordinates."""
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 2:
            raise SnapshotResolutionError("invalid_args", "coordinate must be [x, y].")
        raw_x, raw_y = coordinate[0], coordinate[1]
        if (
            isinstance(raw_x, bool)
            or isinstance(raw_y, bool)
            or not isinstance(raw_x, (int, float))
            or not isinstance(raw_y, (int, float))
        ):
            raise SnapshotResolutionError("invalid_args", "coordinate values must be numeric [x, y].")
        ix, iy = float(raw_x), float(raw_y)
        if not (math.isfinite(ix) and math.isfinite(iy)):
            raise SnapshotResolutionError("invalid_args", "coordinate values must be finite numbers.")

        with self._lock:
            if snapshot_id is not None:
                sid = snapshot_id
            elif window_id is not None:
                sid = self._latest_image_by_window.get(window_id)
                if not sid or sid not in self._snapshots:
                    raise SnapshotResolutionError(
                        "stale",
                        f"No image snapshot available for window '{window_id}'. Call capture(window_id='{window_id}', mode='som' or 'vision') first.",
                    )
            else:
                sid = self._latest_image_snapshot_id

            if not sid or sid not in self._snapshots:
                raise SnapshotResolutionError(
                    "stale",
                    "No image snapshot available to map image coordinates. Call capture(mode='som' or 'vision') first.",
                )
            record = self._snapshots[sid]
            if not record.capture_bounds or not record.image_size:
                raise SnapshotResolutionError(
                    "invalid_args",
                    f"Snapshot '{sid}' has no captured image bounds (capture with mode='som' or 'vision' and verify image capture succeeded).",
                )
            cx, cy, cw, ch = record.capture_bounds
            iw, ih = record.image_size
            if ix < 0 or iy < 0 or ix > iw or iy > ih:
                raise SnapshotResolutionError(
                    "invalid_args",
                    f"Image coordinate [{raw_x}, {raw_y}] is out of bounds for snapshot '{sid}' ({iw}x{ih}).",
                )
            sx = cx + int(round(ix * (cw / max(1, iw))))
            sy = cy + int(round(iy * (ch / max(1, ih))))
            self._snapshots.move_to_end(sid)
            return [sx, sy], record

    def get_latest_for_window(self, window_id: str) -> SnapshotRecord | None:
        """Return the latest stored snapshot for window_id, if present, refreshing LRU recency."""
        with self._lock:
            snap_id = self._latest_by_window.get(window_id)
            if not snap_id or snap_id not in self._snapshots:
                return None
            self._snapshots.move_to_end(snap_id)
            return self._snapshots[snap_id]

    def resolve(self, ref: str) -> tuple[SnapshotRecord, ElementNode]:
        """Resolve an opaque element ref (e.g. 's3:12'), supporting since='latest' aliases and transient lookups."""
        if not isinstance(ref, str) or ":" not in ref:
            raise SnapshotResolutionError(
                "invalid_args",
                f"Invalid element handle '{ref}'. Expected '<snapshot_id>:<index>' from capture().",
            )
        snap_id, _ = ref.split(":", 1)
        with self._lock:
            record = self._snapshots.get(snap_id)
            if record is None:
                raise SnapshotResolutionError(
                    "stale",
                    f"Snapshot '{snap_id}' has expired or does not exist. Re-run capture() before acting.",
                )
            latest_id = self._latest_by_window.get(record.window.window_id)
            if latest_id == snap_id or (record.transient and record.parent_snapshot_id == latest_id):
                element = record.elements_by_ref.get(ref)
                if element is None:
                    raise SnapshotResolutionError(
                        "not_found",
                        f"Element '{ref}' was not present in snapshot '{snap_id}'. Re-run capture() and choose a listed handle.",
                    )
                self._snapshots.move_to_end(snap_id)
                if latest_id and latest_id in self._snapshots and latest_id != snap_id:
                    self._snapshots.move_to_end(latest_id)
                return record, element

            latest_rec = self._snapshots.get(latest_id) if latest_id else None
            if latest_rec is not None and ref in latest_rec.aliases:
                aliased_ref = latest_rec.aliases[ref]
                element = latest_rec.elements_by_ref.get(aliased_ref)
                if element is not None:
                    self._snapshots.move_to_end(snap_id)
                    self._snapshots.move_to_end(latest_id)
                    return latest_rec, element

            raise SnapshotResolutionError(
                "stale",
                f"Handle '{ref}' belongs to superseded snapshot '{snap_id}' (latest for window is '{latest_id}'). Re-run capture() to get fresh handles.",
            )


def diff_elements(
    previous: list[ElementNode],
    current: list[ElementNode],
) -> tuple[list[ElementNode], list[str]]:
    """Return elements added/changed in current plus old refs that disappeared."""
    matched_curr_to_prev, matched_prev_refs = _match_element_pairs(previous, current)
    changed: list[ElementNode] = []
    for idx, el in enumerate(current):
        old = matched_curr_to_prev.get(idx)
        if old is None or old.signature() != el.signature():
            changed.append(el)

    removed_refs = [el.ref for el in previous if el.ref not in matched_prev_refs]
    return changed, removed_refs
