"""TraceLink fault injector CLI (Phase 2).

Usage (repo root, host python — stdlib only):

    cd tracelink/lab && python3 -m injector.cli inject \
        --service api --fault cpu|latency|errors --duration 60

stdout: exactly one machine-readable JSON record per injection
(the ground-truth line). stderr: human-readable progress.
``--no-wait`` returns immediately after registering the window instead of
blocking until the fault expires (used by the Phase 5 evaluation script).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import state

SERVICES = ("frontend", "api", "db-service")
FAULTS = ("cpu", "latency", "errors")
DEFAULT_EXTRA_MS = 300.0
DEFAULT_FAIL_RATE = 1.0
DEFAULT_CPU_MS = 400.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inject", description="TraceLink fault injector (writes faults.jsonl ground truth)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    do = sub.add_parser("inject", help="register one fault window")
    do.add_argument("--service", required=True, choices=SERVICES)
    do.add_argument("--fault", required=True, choices=FAULTS)
    do.add_argument("--duration", required=True, type=float, help="fault window seconds, e.g. 60")
    do.add_argument("--extra-ms", dest="extra_ms", type=float, default=DEFAULT_EXTRA_MS,
                    help="(latency) added latency per request in ms")
    do.add_argument("--fail-rate", dest="fail_rate", type=float, default=DEFAULT_FAIL_RATE,
                    help="(errors) fraction of requests that fail, <=1.0")
    do.add_argument("--cpu-ms", dest="cpu_ms", type=float, default=DEFAULT_CPU_MS,
                    help="(cpu) busy-loop time per request in ms")
    do.add_argument("--no-wait", dest="no_wait", action="store_true",
                    help="return before the window ends (scripts)")
    do.add_argument("--active", type=Path, default=state.DEFAULT_ACTIVE_PATH,
                    help="override active-faults path (tests/eval)")
    do.add_argument("--ground", type=Path, default=state.DEFAULT_GROUND_PATH,
                    help="override ground-truth path (tests/eval)")
    return parser


def params_for(args: argparse.Namespace) -> dict:
    if args.fault == "latency":
        return {"extra_ms": float(args.extra_ms)}
    if args.fault == "errors":
        return {"fail_rate": float(args.fail_rate)}
    if args.fault == "cpu":
        return {"cpu_ms": float(args.cpu_ms)}
    return {}


def inject(
    service: str,
    fault: str,
    duration_s: float,
    *,
    params: dict | None = None,
    active_path: Path | None = None,
    ground_path: Path | None = None,
    now=None,
) -> dict:
    """Programmatic entry point for the Phase 5 evaluation script/tests."""
    return state.register_fault(
        active_path or state.DEFAULT_ACTIVE_PATH,
        ground_path or state.DEFAULT_GROUND_PATH,
        service,
        fault,
        duration_s,
        params,
        now=now,
    )


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    record = state.register_fault(
        args.active,
        args.ground,
        args.service,
        args.fault,
        args.duration,
        params_for(args),
    )
    print(json.dumps(record, separators=(",", ":")))
    print(
        f"fault {record['id']} active until {record['end']}",
        file=sys.stderr,
    )
    if args.no_wait:
        return 0
    end = state.parse_iso(record["end"])
    assert end is not None
    wait = (end - state.now_utc()).total_seconds()
    print(f"blocking {wait:.1f}s until the window ends (Ctrl+C leaves it to expire)", file=sys.stderr)
    try:
        time.sleep(max(0.0, wait))
    except KeyboardInterrupt:
        pass
    remaining = state.prune_expired(args.active)
    print(f"window ended; {remaining} unexpired fault(s) remain", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
