"""Summarize System Operator's local timing log: how much time is the tools vs. the model between calls.

Usage: python scripts/timings.py [path-to-timings.jsonl] [--last N]
Default path: %LOCALAPPDATA%\\system-operator\\timings.jsonl (or SYSTEM_OPERATOR_TIMINGS_FILE).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
from collections import defaultdict
from pathlib import Path


def main() -> None:
    default = os.environ.get("SYSTEM_OPERATOR_TIMINGS_FILE") or str(
        Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "system-operator" / "timings.jsonl"
    )
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("path", nargs="?", default=default)
    parser.add_argument("--last", type=int, default=0, help="only the last N calls")
    args = parser.parse_args()

    path = Path(args.path)
    if not path.exists():
        raise SystemExit(f"No timing log at {path}. Run a task first (SYSTEM_OPERATOR_TIMINGS=0 disables logging).")
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if args.last:
        rows = rows[-args.last :]
    if not rows:
        raise SystemExit("Timing log is empty.")

    # Gaps longer than 10 minutes are a new task, not thinking time.
    gaps = [r["gap_ms"] for r in rows if r.get("gap_ms") is not None and r["gap_ms"] < 600_000]
    service = [r["ms"] for r in rows]
    total_service = sum(service) / 1000
    total_gap = sum(gaps) / 1000
    print(f"{path}\n{len(rows)} calls across {len({r.get('session') for r in rows})} server session(s)")
    print(f"tool time   : {total_service:8.1f} s total, median {statistics.median(service):7.0f} ms per call")
    if gaps:
        print(f"between calls: {total_gap:8.1f} s total, median {statistics.median(gaps):7.0f} ms (model + host)")
        share = total_gap / max(0.001, total_gap + total_service)
        print(f"share of wall time spent between calls: {share:.0%}")

    by_tool: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        by_tool[r["tool"] + (f":{r['action']}" if r.get("action") else "")].append(r["ms"])
    print("\nper tool (calls, median ms, max ms):")
    for name, vals in sorted(by_tool.items(), key=lambda kv: -sum(kv[1])):
        print(f"  {name:24s} {len(vals):5d} {statistics.median(vals):9.0f} {max(vals):9.0f}")

    failures = defaultdict(int)
    for r in rows:
        if r.get("ok") is False:
            failures[r.get("code") or "unknown"] += 1
    if failures:
        print("\nfailures by code:", ", ".join(f"{k}={v}" for k, v in sorted(failures.items(), key=lambda kv: -kv[1])))


if __name__ == "__main__":
    main()
