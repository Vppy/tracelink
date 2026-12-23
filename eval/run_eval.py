#!/usr/bin/env python3
"""Phase 5 live evaluation: N injections vs ground truth -> CSV + summary.

Runs the full 3 services x 3 fault types grid against the live lab stack:

    python3 eval/run_eval.py                       # ~30 min, writes eval/results/
    python3 eval/run_eval.py --only api-errors     # single scenario smoke test

Only the Python standard library is needed on the host (it reuses the Phase 2
injector and POSTs to the Phase 3 engine over HTTP). The engine must be up:

    curl localhost:18600/healthz

Timing design (defaults, all derived from the engine's 15s metric step, its
rolling detector needing 8 baseline points = 2 minutes before the fault, and
its 1-minute PromQL rate windows):

- fault lasts 22s, analysis window 150s
- engine polled 10s and 20s after the fault starts: both polls happen while the
  fault is still active, so the newest logs/traces the engine samples are
  incident evidence (not post-incident healthy traffic)
- consecutive fault starts are 235s apart: at the next scenario's first poll
  the window starts at previous_start + 95s, i.e. after the previous fault's
  1-minute rate window has fully decayed (~82s), while 10 baseline points
  still precede the new fault inside the window.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / "lab"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from eval import runner  # noqa: E402
from injector import cli as injector_cli  # noqa: E402
from injector import state as injector_state  # noqa: E402

DEFAULT_ENGINE_URL = os.environ.get("TL_ENGINE_URL", "http://localhost:18600")
DEFAULT_OUT = ROOT / "eval" / "results" / "eval.csv"
DEFAULT_SUMMARY_OUT = ROOT / "eval" / "results" / "summary.json"


# ----------------------------------------------------------------- engine IO


def check_engine(engine_url: str, timeout: float = 5.0) -> dict:
    request = urllib.request.Request(
        engine_url.rstrip("/") + "/healthz", headers={"Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def query_engine(engine_url: str, window_s: int, timeout: float = 180.0) -> dict:
    """POST /incident over the last ``window_s`` seconds; returns the report."""
    body = json.dumps({"analysis_window_s": int(window_s)}).encode("utf-8")
    request = urllib.request.Request(
        engine_url.rstrip("/") + "/incident",
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


# ----------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="TraceLink Phase 5 evaluation (live injections vs ground truth)"
    )
    parser.add_argument("--engine-url", default=DEFAULT_ENGINE_URL)
    parser.add_argument(
        "--duration",
        type=float,
        default=22.0,
        help="fault window seconds (must be >= max(polls) so polls fall inside the fault)",
    )
    parser.add_argument(
        "--window",
        type=int,
        default=150,
        help="engine analysis window seconds (>= max(polls)+120 for 8 baseline points)",
    )
    parser.add_argument(
        "--polls",
        default="10,20",
        help="comma-separated seconds after fault start to query the engine",
    )
    parser.add_argument(
        "--cycle",
        type=float,
        default=235.0,
        help="seconds between consecutive fault starts (previous incident + 1m rate decay must leave the window)",
    )
    parser.add_argument("--services", default=",".join(runner.SERVICES))
    parser.add_argument("--faults", default=",".join(runner.FAULTS))
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated scenario names to run instead of the full grid (e.g. api-errors)",
    )
    parser.add_argument("--ground", type=Path, default=injector_state.DEFAULT_GROUND_PATH)
    parser.add_argument("--active", type=Path, default=injector_state.DEFAULT_ACTIVE_PATH)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="per-scenario CSV path")
    parser.add_argument(
        "--summary-out", type=Path, default=DEFAULT_SUMMARY_OUT, help="summary JSON path"
    )
    parser.add_argument("--timeout", type=float, default=180.0, help="engine request timeout (s)")
    return parser


def _csv_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def validate_args(args: argparse.Namespace, scenario_list: list[runner.Scenario], parser):
    """Validate timing constraints; returns the parsed poll delays."""
    polls: list[float] = []
    for item in _csv_list(args.polls):
        try:
            polls.append(float(item))
        except ValueError:
            parser.error(f"--polls: not a number: {item!r}")
    if not polls or any(delay <= 0 for delay in polls):
        parser.error("--polls must list positive seconds")
    if polls != sorted(polls):
        parser.error("--polls must be in ascending order")
    if args.duration <= 0:
        parser.error("--duration must be positive")
    if args.window < max(polls) + 120:
        parser.error(
            f"--window must be >= max(polls)+120 ({max(polls) + 120:.0f}s) so the rolling "
            "detector has 8 baseline points (2 min @ 15s step) before the fault at the last poll"
        )
    if args.duration < max(polls):
        parser.error(
            f"--duration must be >= max(polls) ({max(polls):g}s) so every poll happens while the "
            "fault is active (the engine samples the newest logs/traces)"
        )
    if len(scenario_list) > 1:
        min_cycle = args.window - min(polls) + args.duration + 70
        if args.cycle < min_cycle:
            parser.error(
                f"--cycle must be >= {min_cycle:.0f}s (window - min(polls) + duration + 70) so the "
                "previous fault's 1-minute rate window has fully decayed before the next scenario's "
                "first poll (and its anomaly is out of the window)"
            )
    return polls


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    scenario_list = runner.scenarios(
        services=_csv_list(args.services) or list(runner.SERVICES),
        faults=_csv_list(args.faults) or list(runner.FAULTS),
        only=_csv_list(args.only) or None,
    )
    if not scenario_list:
        parser.error("no scenarios selected (check --services/--faults/--only)")
    polls = validate_args(args, scenario_list, parser)

    def log(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    try:
        health = check_engine(args.engine_url)
    except Exception as exc:  # noqa: BLE001
        log(
            f"error: engine not reachable at {args.engine_url} ({exc}).\n"
            "start it first (see README 'Query the engine'), then re-run."
        )
        return 2

    log(f"engine healthy: {health}")
    log(
        f"eval plan: {len(scenario_list)} scenario(s) {[s.name for s in scenario_list]}, "
        f"duration={args.duration:g}s, window={args.window}s, polls={polls}s, cycle={args.cycle:g}s"
    )
    if len(scenario_list) > 1:
        log(f"estimated wall time: {len(scenario_list) * args.cycle:.0f}s (~{len(scenario_list) * args.cycle / 60:.1f} min)")

    def inject_fn(service: str, fault: str, duration_s: float) -> dict:
        params = injector_cli.params_for(
            argparse.Namespace(
                fault=fault,
                extra_ms=injector_cli.DEFAULT_EXTRA_MS,
                fail_rate=injector_cli.DEFAULT_FAIL_RATE,
                cpu_ms=injector_cli.DEFAULT_CPU_MS,
            )
        )
        return injector_cli.inject(
            service,
            fault,
            duration_s,
            params=params,
            active_path=args.active,
            ground_path=args.ground,
        )

    def query_fn(window_s: int) -> dict:
        return query_engine(args.engine_url, window_s, timeout=args.timeout)

    started = time.time()
    try:
        rows = runner.run_scenarios(
            scenario_list,
            inject_fn=inject_fn,
            query_fn=query_fn,
            sleep_fn=time.sleep,
            now_fn=time.time,
            duration_s=args.duration,
            window_s=args.window,
            polls=polls,
            cycle_s=args.cycle,
            log=log,
        )
    finally:
        try:
            injector_state.prune_expired(args.active)
        except Exception:  # pragma: no cover - best-effort cleanup
            pass

    out_path = runner.write_csv(rows, args.out)
    summary = runner.summarize(rows)
    summary_doc = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "elapsed_s": round(time.time() - started, 1),
        "config": {
            "engine_url": args.engine_url,
            "duration_s": args.duration,
            "analysis_window_s": args.window,
            "polls_s": polls,
            "cycle_s": args.cycle,
            "scenarios": [s.name for s in scenario_list],
        },
        "summary": summary,
    }
    args.summary_out.parent.mkdir(parents=True, exist_ok=True)
    args.summary_out.write_text(json.dumps(summary_doc, indent=2) + "\n", encoding="utf-8")

    print(runner.format_summary(summary))
    print(f"\ncsv: {out_path}")
    print(f"summary: {args.summary_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
