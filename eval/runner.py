"""Phase 5 evaluation logic: score incident reports against ground truth.

Everything in this module is deterministic and live-free (unit-tested with
synthetic reports and a fake clock). ``eval/run_eval.py`` wires it to the
live lab stack, the fault injector and the engine HTTP API.

Metrics
-------
- top-1 / top-3 accuracy: is the injected service the engine's #1 / in its
  top 3 ranked root causes?
- time-to-diagnosis: seconds from the fault's ground-truth start until the
  first engine poll that names the injected service as #1 (and, separately,
  the first poll where it is in the top 3). Blank if never within the polls.
- timestamp-only baseline: rank services by their earliest incident symptom
  in the timeline (metric anomaly, ERROR log line, or failing span); ties are
  alphabetical. The same accuracy metrics are applied.
"""

from __future__ import annotations

import csv
import json
import statistics
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable

SERVICES = ("frontend", "api", "db-service")
FAULTS = ("cpu", "latency", "errors")

CSV_COLUMNS = [
    "scenario",
    "service",
    "fault",
    "fault_id",
    "fault_start",
    "fault_end",
    "detected",
    "top1",
    "top2",
    "top3",
    "top1_hit",
    "top3_hit",
    "ranking",
    "anchor_service",
    "anchor_metric",
    "anchor_ts",
    "confidence",
    "time_to_diagnosis_s",
    "top3_time_to_diagnosis_s",
    "baseline_top1",
    "baseline_top1_hit",
    "baseline_top3_hit",
    "baseline_ranking",
    "polls",
]


@dataclass(frozen=True)
class Scenario:
    service: str
    fault: str

    @property
    def name(self) -> str:
        return f"{self.service}-{self.fault}"


def scenarios(
    services: Iterable[str] = SERVICES,
    faults: Iterable[str] = FAULTS,
    only: Iterable[str] | None = None,
) -> list[Scenario]:
    """Deterministic scenario grid (service-major), optionally filtered."""
    allowed = {x.strip() for x in only} if only else None
    out = [Scenario(service, fault) for service in services for fault in faults]
    if allowed is not None:
        out = [scn for scn in out if scn.name in allowed]
    return out


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()


# ------------------------------------------------------------------ scoring


def report_ranking(report: dict | None) -> list[str]:
    """Services in the engine's root-cause order (rank 1 first)."""
    return [
        rc["service"]
        for rc in ((report or {}).get("root_causes") or [])
        if rc.get("service")
    ]


def _is_symptom(event: dict) -> bool:
    """Incident evidence: metric anomaly, ERROR log line, or failing span."""
    kind = event.get("kind")
    text = str(event.get("text") or "")
    if kind == "metric":
        return True
    if kind == "log":
        return text.startswith("ERROR:")
    if kind == "trace":
        return " ERROR" in text
    return False


def baseline_ranking(report: dict | None) -> list[str]:
    """Timestamp-only baseline: services ordered by earliest incident symptom.

    Symptoms are metric anomalies, ERROR log lines and failing trace spans.
    Routine INFO logs and healthy root spans are ignored (otherwise "earliest
    timestamp" would just be whichever service happened to log first in the
    pre-incident part of the window). Ties at the same epoch are broken
    alphabetically for determinism.
    """
    first_seen: dict[str, float] = {}
    for event in (report or {}).get("timeline") or []:
        if not _is_symptom(event):
            continue
        service = event.get("service")
        ts = event.get("ts")
        if not service or ts is None:
            continue
        ts = float(ts)
        if service not in first_seen or ts < first_seen[service]:
            first_seen[service] = ts
    # ties at the same epoch are broken alphabetically for determinism
    return [svc for svc, _ in sorted(first_seen.items(), key=lambda kv: (kv[1], kv[0]))]


def evaluate_report(report: dict | None, true_service: str) -> dict:
    """Compare one incident report with the ground-truth root-cause service."""
    report = report or {}
    ranking = report_ranking(report)
    baseline = baseline_ranking(report)
    anchor = (report.get("incident") or {}).get("anchor_anomaly") or {}
    return {
        "detected": bool(report.get("incident")) and bool(ranking),
        "ranking": ranking,
        "top1": ranking[0] if ranking else None,
        "top2": ranking[1] if len(ranking) > 1 else None,
        "top3": ranking[2] if len(ranking) > 2 else None,
        "top1_hit": bool(ranking) and ranking[0] == true_service,
        "top3_hit": true_service in ranking[:3],
        "baseline_ranking": baseline,
        "baseline_top1": baseline[0] if baseline else None,
        "baseline_top1_hit": bool(baseline) and baseline[0] == true_service,
        "baseline_top3_hit": true_service in baseline[:3],
        "anchor_service": anchor.get("service"),
        "anchor_metric": anchor.get("metric"),
        "anchor_ts": anchor.get("ts_iso"),
        "confidence": report.get("confidence", 0.0),
    }


def _poll_record(poll: dict) -> dict:
    """Compact JSON-friendly record of one engine poll (stored in the CSV)."""
    return {
        "scheduled_s": poll["scheduled_s"],
        "observed_s": poll["observed_s"],
        "detected": poll["detected"],
        "top1": poll["top1"],
        "top3": poll["top3"],
        "ranking": poll["ranking"][:3],
        "top1_hit": poll["top1_hit"],
        "top3_hit": poll["top3_hit"],
        "baseline_top1": poll["baseline_top1"],
        "baseline_top1_hit": poll["baseline_top1_hit"],
        "baseline_top3_hit": poll["baseline_top3_hit"],
    }


# -------------------------------------------------------------- orchestration


def run_scenarios(
    scenario_list: list[Scenario],
    *,
    inject_fn: Callable[[str, str, float], dict],
    query_fn: Callable[[int], dict],
    sleep_fn: Callable[[float], None],
    now_fn: Callable[[], float],
    duration_s: float,
    window_s: int,
    polls: list[float],
    cycle_s: float = 0.0,
    log: Callable[[str], None] | None = None,
) -> list[dict]:
    """Run each scenario on the live stack and return one result row per scenario.

    Timing (all relative to the ground-truth fault start T0):
    - poll at ``d`` seconds: wait until T0+d, then ask the engine for a report
      over the last ``window_s`` seconds;
    - the next fault starts no earlier than T0 + ``cycle_s`` so the previous
      incident's anomalies have slid out of the analysis window.
    """
    if not polls or any(d <= 0 for d in polls) or list(polls) != sorted(polls):
        raise ValueError("polls must be a non-empty ascending list of positive seconds")
    if window_s <= 0 or duration_s <= 0:
        raise ValueError("window_s and duration_s must be positive")

    def say(msg: str) -> None:
        if log is not None:
            log(msg)

    rows: list[dict] = []
    total = len(scenario_list)
    for index, scn in enumerate(scenario_list, start=1):
        record = inject_fn(scn.service, scn.fault, duration_s)
        start_s = _epoch(record["start"])
        say(f"[{index}/{total}] {scn.name}: fault {record.get('id')} active {record.get('start')} -> {record.get('end')}")

        poll_results: list[dict] = []
        for delay in polls:
            wait = (start_s + float(delay)) - now_fn()
            if wait > 0:
                sleep_fn(wait)
            report = query_fn(int(window_s))
            observed = now_fn() - start_s
            outcome = evaluate_report(report, scn.service)
            outcome["scheduled_s"] = float(delay)
            outcome["observed_s"] = round(observed, 2)
            poll_results.append(outcome)
            say(
                f"    poll @ {outcome['observed_s']}s: detected={outcome['detected']} "
                f"top1={outcome['top1']} top3={outcome['ranking'][:3]} "
                f"top1_hit={outcome['top1_hit']} top3_hit={outcome['top3_hit']} "
                f"baseline_top1={outcome['baseline_top1']}"
            )

        final = poll_results[-1]
        first_top1 = next((p for p in poll_results if p["top1_hit"]), None)
        first_top3 = next((p for p in poll_results if p["top3_hit"]), None)
        row = {
            "scenario": scn.name,
            "service": scn.service,
            "fault": scn.fault,
            "fault_id": record.get("id", ""),
            "fault_start": record.get("start", ""),
            "fault_end": record.get("end", ""),
            "detected": final["detected"],
            "top1": final["top1"] or "",
            "top2": final["top2"] or "",
            "top3": final["top3"] or "",
            "top1_hit": final["top1_hit"],
            "top3_hit": final["top3_hit"],
            "ranking": ";".join(final["ranking"]),
            "anchor_service": final["anchor_service"] or "",
            "anchor_metric": final["anchor_metric"] or "",
            "anchor_ts": final["anchor_ts"] or "",
            "confidence": final["confidence"],
            "time_to_diagnosis_s": first_top1["observed_s"] if first_top1 else "",
            "top3_time_to_diagnosis_s": first_top3["observed_s"] if first_top3 else "",
            "baseline_top1": final["baseline_top1"] or "",
            "baseline_top1_hit": final["baseline_top1_hit"],
            "baseline_top3_hit": final["baseline_top3_hit"],
            "baseline_ranking": ";".join(final["baseline_ranking"]),
            "polls": json.dumps([_poll_record(p) for p in poll_results], separators=(",", ":")),
        }
        rows.append(row)
        say(
            f"    => {scn.name}: top1_hit={row['top1_hit']} top3_hit={row['top3_hit']} "
            f"ttd_top1={row['time_to_diagnosis_s'] or 'n/a'} "
            f"ttd_top3={row['top3_time_to_diagnosis_s'] or 'n/a'} "
            f"baseline_top1_hit={row['baseline_top1_hit']}"
        )

        if index < total and cycle_s > 0:
            gap = (start_s + float(cycle_s)) - now_fn()
            if gap > 0:
                sleep_fn(gap)
    return rows


# ------------------------------------------------------------------ reporting


def _csv_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    return value


def write_csv(rows: list[dict], path: str | Path) -> Path:
    """Write one row per scenario to ``path`` with the fixed CSV columns."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: _csv_value(row.get(key, "")) for key in CSV_COLUMNS})
    return path


def _accuracy(hits: int, total: int) -> float:
    return round(hits / total, 4) if total else 0.0


def _ttd_stats(rows: list[dict], column: str) -> dict:
    values = [float(row[column]) for row in rows if row.get(column) not in ("", None)]
    if not values:
        return {"n": 0, "mean_s": None, "median_s": None, "min_s": None, "max_s": None}
    return {
        "n": len(values),
        "mean_s": round(statistics.fmean(values), 2),
        "median_s": round(statistics.median(values), 2),
        "min_s": round(min(values), 2),
        "max_s": round(max(values), 2),
    }


def _group_stats(subset: list[dict]) -> dict:
    n = len(subset)
    top1 = sum(1 for r in subset if r.get("top1_hit"))
    top3 = sum(1 for r in subset if r.get("top3_hit"))
    return {
        "n": n,
        "top1_hits": top1,
        "top1_accuracy": _accuracy(top1, n),
        "top3_accuracy": _accuracy(top3, n),
        "baseline_top1_hits": sum(1 for r in subset if r.get("baseline_top1_hit")),
        "baseline_top1_accuracy": _accuracy(
            sum(1 for r in subset if r.get("baseline_top1_hit")), n
        ),
        "baseline_top3_accuracy": _accuracy(
            sum(1 for r in subset if r.get("baseline_top3_hit")), n
        ),
    }


def summarize(rows: list[dict]) -> dict:
    """Aggregate accuracy / time-to-diagnosis / baseline numbers."""
    n = len(rows)
    top1_hits = sum(1 for r in rows if r.get("top1_hit"))
    top3_hits = sum(1 for r in rows if r.get("top3_hit"))
    b1_hits = sum(1 for r in rows if r.get("baseline_top1_hit"))
    b3_hits = sum(1 for r in rows if r.get("baseline_top3_hit"))
    by_fault = {
        fault: _group_stats([r for r in rows if r.get("fault") == fault])
        for fault in sorted({r.get("fault") for r in rows if r.get("fault")})
    }
    by_service = {
        svc: _group_stats([r for r in rows if r.get("service") == svc])
        for svc in sorted({r.get("service") for r in rows if r.get("service")})
    }
    return {
        "n": n,
        "top1_hits": top1_hits,
        "top1_accuracy": _accuracy(top1_hits, n),
        "top3_hits": top3_hits,
        "top3_accuracy": _accuracy(top3_hits, n),
        "baseline_top1_hits": b1_hits,
        "baseline_top1_accuracy": _accuracy(b1_hits, n),
        "baseline_top3_hits": b3_hits,
        "baseline_top3_accuracy": _accuracy(b3_hits, n),
        "time_to_diagnosis_s": _ttd_stats(rows, "time_to_diagnosis_s"),
        "top3_time_to_diagnosis_s": _ttd_stats(rows, "top3_time_to_diagnosis_s"),
        "by_fault": by_fault,
        "by_service": by_service,
    }


def _fmt_ttd(stats: dict) -> str:
    if stats["n"] == 0:
        return "none diagnosed"
    return (
        f"n={stats['n']}, median={stats['median_s']}s, mean={stats['mean_s']}s "
        f"(min={stats['min_s']}s, max={stats['max_s']}s)"
    )


def format_summary(summary: dict) -> str:
    """Human-readable evaluation summary (printed to stdout; used in README)."""
    n = summary["n"]
    lines = [f"TraceLink Phase 5 evaluation — {n} scenario(s)"]
    lines.append(
        f"  engine top-1 accuracy: {summary['top1_hits']}/{n} ({summary['top1_accuracy'] * 100:.1f}%)"
    )
    lines.append(
        f"  engine top-3 accuracy: {summary['top3_hits']}/{n} ({summary['top3_accuracy'] * 100:.1f}%)"
    )
    lines.append(
        f"  timestamp-only baseline: top-1 {summary['baseline_top1_hits']}/{n} "
        f"({summary['baseline_top1_accuracy'] * 100:.1f}%), top-3 {summary['baseline_top3_hits']}/{n} "
        f"({summary['baseline_top3_accuracy'] * 100:.1f}%)"
    )
    lines.append(f"  time-to-diagnosis (top-1): {_fmt_ttd(summary['time_to_diagnosis_s'])}")
    lines.append(f"  time-to-diagnosis (top-3): {_fmt_ttd(summary['top3_time_to_diagnosis_s'])}")
    lines.append("  by fault:")
    for fault, stats in summary["by_fault"].items():
        lines.append(
            f"    {fault:<8} top-1 {stats['top1_hits']}/{stats['n']} ({stats['top1_accuracy'] * 100:.1f}%), "
            f"top-3 {stats['top3_accuracy'] * 100:.1f}%, baseline top-1 {stats['baseline_top1_accuracy'] * 100:.1f}%"
        )
    lines.append("  by service:")
    for svc, stats in summary["by_service"].items():
        lines.append(
            f"    {svc:<10} top-1 {stats['top1_hits']}/{stats['n']} ({stats['top1_accuracy'] * 100:.1f}%), "
            f"top-3 {stats['top3_accuracy'] * 100:.1f}%, baseline top-1 {stats['baseline_top1_accuracy'] * 100:.1f}%"
        )
    return "\n".join(lines)
