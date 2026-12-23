"""Pure view-model helpers for the TraceLink Streamlit UI (Phase 4).

No Streamlit imports live here, so the rendering logic is deterministic and
unit-testable without a Streamlit runtime. ``ui/app.py`` is a thin layer on
top of these functions.
"""

from __future__ import annotations

from datetime import datetime, timezone

from correlate.engine import timeline_view

KINDS = ("metric", "log", "trace")
LABELS = ("metric", "trace_id", "time-fallback")


def _bucket_iso(epoch_s: float) -> str:
    return (
        datetime.fromtimestamp(epoch_s, tz=timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def summary(report: dict | None) -> dict:
    """Card-friendly headline values for an incident report."""
    report = report or {}
    incident = report.get("incident")
    if not incident:
        return {
            "detected": False,
            "note": report.get("note") or "no incident detected",
            "top_service": None,
            "top_score": None,
            "confidence": report.get("confidence", 0.0),
            "anchor_service": None,
            "anchor_metric": None,
            "anchor_value": None,
            "anchor_z": None,
            "anchor_ts": None,
            "window": [],
            "services": [],
            "anomaly_count": 0,
            "event_count": len(report.get("timeline") or []),
        }
    anchor = incident.get("anchor_anomaly") or {}
    root_causes = report.get("root_causes") or []
    top = root_causes[0] if root_causes else {}
    return {
        "detected": True,
        "note": None,
        "top_service": top.get("service"),
        "top_score": top.get("score"),
        "confidence": report.get("confidence", 0.0),
        "anchor_service": anchor.get("service"),
        "anchor_metric": anchor.get("metric"),
        "anchor_value": anchor.get("formatted"),
        "anchor_z": anchor.get("z"),
        "anchor_ts": anchor.get("ts_iso"),
        "window": incident.get("window_iso") or [],
        "services": incident.get("services") or [],
        "anomaly_count": len(incident.get("anomalies") or []),
        "event_count": len(report.get("timeline") or []),
    }


def root_cause_rows(report: dict | None) -> list[dict]:
    """One row per ranked root-cause candidate (score components as columns)."""
    rows = []
    for rc in (report or {}).get("root_causes") or []:
        comps = rc.get("components") or {}
        rows.append(
            {
                "rank": rc.get("rank"),
                "service": rc.get("service"),
                "score": rc.get("score"),
                "earliest_anomaly": comps.get("earliest_anomaly"),
                "deepest_failing_span": comps.get("deepest_failing_span"),
                "error_log_density": comps.get("error_log_density"),
            }
        )
    return rows


def evidence_lines(report: dict | None) -> list[str]:
    """Ranked evidence bullets, prefixed with the candidate they belong to."""
    out = []
    for rc in (report or {}).get("root_causes") or []:
        for line in rc.get("evidence") or []:
            out.append(f"#{rc.get('rank')} {rc.get('service')}: {line}")
    return out


def timeline_items(report: dict | None) -> list[dict]:
    """ISO-stamped timeline from the engine's public helper."""
    return timeline_view(report or {})


def filter_timeline(
    items: list[dict],
    *,
    kinds: list[str] | None = None,
    services: list[str] | None = None,
    labels: list[str] | None = None,
    trace_id: str = "",
    text: str = "",
) -> list[dict]:
    """Deterministic AND-filter over timeline items (empty/None = no filter)."""
    kind_set = set(kinds) if kinds else None
    service_set = set(services) if services else None
    label_set = set(labels) if labels else None
    tid = (trace_id or "").strip().lower()
    needle = (text or "").strip().lower()
    out = []
    for item in items:
        if kind_set is not None and item["kind"] not in kind_set:
            continue
        if service_set is not None and item["service"] not in service_set:
            continue
        if label_set is not None and item.get("label") not in label_set:
            continue
        if tid and tid not in (item.get("trace_id") or "").lower():
            continue
        if needle and needle not in item["text"].lower():
            continue
        out.append(item)
    return out


def timeline_rows(items: list[dict]) -> list[dict]:
    """Shape filtered timeline items for display in a table."""
    return [
        {
            "ts": item["ts_iso"],
            "kind": item["kind"],
            "service": item["service"],
            "link": item.get("label") or "",
            "trace_id": item.get("trace_id") or "",
            "event": item["text"],
        }
        for item in items
    ]


def timeline_buckets(items: list[dict], bucket_s: int = 15) -> list[dict]:
    """Event counts per ``bucket_s`` bucket by kind (for the timeline chart)."""
    bucket_s = max(1, int(bucket_s))
    counts: dict[int, dict] = {}
    for item in items:
        key = int(item["epoch"] // bucket_s) * bucket_s
        bucket = counts.setdefault(
            key, {"bucket": _bucket_iso(key), "epoch": key, "metric": 0, "log": 0, "trace": 0}
        )
        kind = item["kind"]
        bucket[kind] = bucket.get(kind, 0) + 1
    return [counts[key] for key in sorted(counts)]
