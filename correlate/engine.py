"""Rule-based correlation engine: anomaly -> window -> links -> root causes.

All logic is deterministic and explainable; weights live in
``correlate/engine.json``. No ML.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Fetch expressions (single source of truth; the fixture recorder reuses them).
CPU_EXPR = "tracelink_process_cpu_percent"
P95_EXPR = (
    "histogram_quantile(0.95, sum by (le, service) "
    "(rate(tracelink_request_latency_seconds_bucket[1m])))"
)
ERR_EXPR = 'sum by (service) (rate(tracelink_requests_total{status=~"5.."}[1m]))'
METRIC_EXPRS = {"cpu_percent": CPU_EXPR, "p95_latency_s": P95_EXPR, "error_rate": ERR_EXPR}

_DEFAULTS: dict = {
    "analysis": {
        "step_s": 15, "window_points": 12, "min_points": 8, "z_threshold": 3.0,
        "cooldown_s": 60,
        # practical significance floors: statistical spikes below these are
        # noise (e.g. ~1% cpu jitter against a ~0% baseline)
        "min_delta": {"cpu_percent": 20.0, "p95_latency_s": 0.1, "error_rate": 0.05},
    },
    "incident": {"before_s": 300, "after_s": 120},
    "pull": {"max_traces_per_service": 10, "search_limit": 30, "max_logs_per_service": 300,
             # cap is a guard only; per-service pull caps bound the normal size
             "max_timeline_events": 2000},
    "weights": {"earliest_anomaly": 0.4, "deepest_failing_span": 0.3, "error_log_density": 0.3},
}

HOSTS = ("frontend", "api", "db-service")  # known topology order for pulls


def load_config(path: str | Path | None = None) -> dict:
    """Defaults merged with (optional) JSON config file."""
    cfg = json.loads(json.dumps(_DEFAULTS))  # deep-ish copy
    if path is None:
        path = Path(__file__).resolve().parent / "engine.json"
    path = Path(path)
    if path.exists():
        with open(path, "r", encoding="utf-8") as fh:
            overlay = json.load(fh)
        for section, values in overlay.items():
            if isinstance(values, dict) and isinstance(cfg.get(section), dict):
                cfg[section].update(values)
            else:
                cfg[section] = values
    return cfg


# ---------------------------------------------------------------- anomalies


def _rolling_anomalies(
    values: list[tuple[float, float]],
    *,
    window_points: int,
    min_points: int,
    z_threshold: float,
    cooldown_s: float,
    min_delta: float,
    metric: str,
    service: str,
) -> list[dict]:
    """Rolling z-score detector over one series (deterministic).

                    {"z": 3.0, ...}
    A point is anomalous when its z-score against the trailing window of
    prior points exceeds ``z_threshold`` AND the change is practically
    significant (at least ``min_delta`` above the window mean — a spike from
    a perfectly flat baseline still counts while ~1% jitter does not).
    Consecutive hits inside ``cooldown_s`` collapse to the first hit, so a
    sustained fault yields ONE anomaly per metric (per cooldown).
    """
    out: list[dict] = []
    last_ts = -math.inf
    for i, (ts, value) in enumerate(values):
        history = [v for _, v in values[max(0, i - window_points):i]]
        if len(history) < min_points:
            continue
        mean = sum(history) / len(history)
        var = sum((v - mean) ** 2 for v in history) / len(history)
        std = math.sqrt(var)
        if std <= 1e-12:
            z = math.inf if value > mean else 0.0
        else:
            z = (value - mean) / std
        if z >= z_threshold and (value - mean) >= min_delta and ts > last_ts + cooldown_s:
            out.append(
                {
                    "service": service,
                    "metric": metric,
                    "ts": ts,
                    "value": value,
                    "z": min(z, 999.0),  # cap for stable serialization
                }
            )
            last_ts = ts
    return out


def _zero_filled(
    values: list[tuple[float, float]], start_s: int, end_s: int, step: int
) -> list[tuple[float, float]]:
    """Put a series on the query's step grid, filling missing steps with 0.0.

    Prometheus omits evaluation steps where a summed rate has no underlying
    series at all. For the 5xx rate that means: before a service's first-ever
    error, the series only starts at the first failing scrape, so the quiet
    baseline is invisible and the rolling detector would have no history.
    A missing 5xx-rate step is semantically zero errors/s, so fill the grid
    (real samples always win; any off-grid samples are kept).
    """
    by_ts = {float(ts): value for ts, value in values}
    grid: list[tuple[float, float]] = []
    ts = float(start_s)
    end = float(end_s)
    step_f = float(step)
    while ts <= end + 1e-9:
        grid.append((ts, by_ts.pop(ts, 0.0)))
        ts += step_f
    grid.extend(sorted(by_ts.items()))
    grid.sort(key=lambda item: item[0])
    return grid


def analyze(prom, start_s: int, end_s: int, cfg: dict) -> list[dict]:
    """Detect anomalies for all services in the analysis window."""
    step = cfg["analysis"]["step_s"]
    out: list[dict] = []
    for metric, expr in METRIC_EXPRS.items():
        for series in prom.query_range(expr, start_s, end_s, step):
            service = series["metric"].get("service") or series["metric"].get("service_name")
            if not service:
                continue
            values = [(ts, v) for ts, v in series["values"] if start_s <= ts <= end_s]
            if metric == "error_rate":
                values = _zero_filled(values, start_s, end_s, step)
            out.extend(
                _rolling_anomalies(
                    values,
                    window_points=cfg["analysis"]["window_points"],
                    min_points=cfg["analysis"]["min_points"],
                    z_threshold=cfg["analysis"]["z_threshold"],
                    cooldown_s=cfg["analysis"]["cooldown_s"],
                    min_delta=float(cfg["analysis"].get("min_delta", {}).get(metric, 0.0)),
                    metric=metric,
                    service=service,
                )
            )
    out.sort(key=lambda a: (a["ts"], a["service"], a["metric"]))
    return out


def _in_window(anomaly: dict, start_s: float, end_s: float) -> bool:
    return start_s <= anomaly["ts"] <= end_s


def _ns(raw) -> int:
    """Parse a unix-nano field that may be int, numeric string, or missing."""
    try:
        return int(str(raw))
    except (TypeError, ValueError):
        return 0


def _format_value(metric: str, value: float) -> str:
    if metric == "p95_latency_s":
        return f"{value * 1000:.0f}ms"
    if metric == "cpu_percent":
        return f"{value:.1f}%"
    return f"{value:.3f}/s"


# ------------------------------------------------------------------ linking


def _link_labels(timeline: list[dict], trace_ids: set[str]) -> None:
    """Label each event with HOW it is linked to the incident evidence.

    - trace events: always linked by trace identity ("trace_id").
    - log events: "trace_id" when their trace_id matches a fetched trace,
      otherwise "time-fallback" (same service, inside the incident window).
    - metric events are the anchor ("metric").
    """
    for event in timeline:
        if event["kind"] == "trace":
            event["label"] = "trace_id"
        elif event["kind"] == "log":
            event["label"] = "trace_id" if event.get("trace_id") in trace_ids else "time-fallback"
        else:
            event["label"] = "metric"


# ------------------------------------------------------------------ scoring


def _span_depths(spans: list[dict]) -> dict[str, int]:
    """Depth of every span within its trace tree (root = 0, via parent ids)."""
    by_id = {s["span_id"]: s for s in spans}
    memo: dict[str, int] = {}

    def depth(span_id: str, seen: frozenset = frozenset()) -> int:
        if span_id in memo:
            return memo[span_id]
        if span_id in seen:  # defensive: cycle -> treat as root
            return 0
        span = by_id.get(span_id)
        if span is None or not span.get("parent_id") or span["parent_id"] not in by_id:
            memo[span_id] = 0
            return 0
        value = 1 + depth(span["parent_id"], seen | {span_id})
        memo[span_id] = value
        return value

    return {s["span_id"]: depth(s["span_id"]) for s in spans}


def _score_root_causes(
    anomalies: list[dict],
    failing_spans: list[dict],
    error_logs: list[dict],
    cfg: dict,
    window: tuple[float, float],
    service_depths: dict[str, int] | None = None,
) -> tuple[list[dict], float]:
    """Explainable root-cause scoring.

    Components (weights from engine.json):
    - earliest_anomaly: 1.0 for services whose first anomaly is within one
      metric sample (``analysis.step_s``) of the window's earliest anomaly;
      later services scaled linearly by the remaining lag. Sub-step ordering
      is not observable (the metric grid is coarser than the reaction times),
      so near-simultaneous anomalies must not be ranked by grid phase.
    - deepest_failing_span: service span depth / deepest failing-span depth.
    - error_log_density: share of ERROR log lines in the window.

    Ties are broken by trace-tree depth (a deeper anomalous service is the
    more likely origin: in a linear request chain the caller's latency/error
    is a downstream symptom of the callee), then alphabetically. Confidence =
    top score / sum of all candidate scores.
    """
    weights = cfg["weights"]
    depths = service_depths or {}
    step_s = float(cfg.get("analysis", {}).get("step_s", 15))
    window_len = max(1e-9, window[1] - window[0])
    services = {a["service"] for a in anomalies} | {sp["service"] for sp, _ in failing_spans} | {
        e["service"] for e in error_logs
    }

    earliest_ts = min((a["ts"] for a in anomalies), default=None)
    deepest = max((d for _, d in failing_spans), default=0)
    error_total = len(error_logs)

    candidates = []
    raw_scores: dict[str, float] = {}
    for service in sorted(services):
        svc_anoms = sorted(a["ts"] for a in anomalies if a["service"] == service)
        c_e = 0.0
        lag = 0.0
        if earliest_ts is not None and svc_anoms:
            lag = max(0.0, svc_anoms[0] - earliest_ts)
            if lag <= step_s:
                c_e = 1.0  # same metric sample: ordering is not observable
            else:
                c_e = max(0.0, 1.0 - (lag - step_s) / window_len)
        svc_spans = [(s, d) for s, d in failing_spans if s["service"] == service]
        c_d = max((d for _, d in svc_spans), default=0) / deepest if deepest > 0 else 0.0
        svc_err_logs = sum(1 for e in error_logs if e["service"] == service)
        c_l = svc_err_logs / error_total if error_total > 0 else 0.0
        score = weights["earliest_anomaly"] * c_e + weights["deepest_failing_span"] * c_d + weights["error_log_density"] * c_l
        evidence = []
        if earliest_ts is not None and svc_anoms:
            first_anom = next(a for a in anomalies if a["service"] == service and a["ts"] == svc_anoms[0])
            if lag < 1e-6:
                when = "earliest anomaly in window"
            elif lag <= step_s:
                when = f"anomaly within one {step_s:.0f}s sample of earliest (+{lag:.0f}s)"
            else:
                when = f"anomaly at +{lag:.0f}s after earliest"
            evidence.append(
                f"{when}: {first_anom['metric']}={_format_value(first_anom['metric'], first_anom['value'])} "
                f"(z>={cfg['analysis']['z_threshold']})"
            )
        if svc_spans:
            best = max(svc_spans, key=lambda sd: sd[1])
            evidence.append(
                f"deepest failing span depth={best[1]}/{deepest} ({best[0]['name']}"
                + (f", {best[0].get('status_message')}" if best[0].get("status_message") else "")
                + ")"
            )
        if error_total > 0:
            evidence.append(f"ERROR log density: {svc_err_logs}/{error_total} lines in window")
        if depths.get(service):
            evidence.append(f"span depth in trace tree: {depths[service]}")
        raw_scores[service] = score
        candidates.append(
            {
                "service": service,
                "score": round(score, 4),
                "components": {
                    "earliest_anomaly": round(c_e, 4),
                    "deepest_failing_span": round(c_d, 4),
                    "error_log_density": round(c_l, 4),
                },
                "evidence": evidence,
            }
        )
    candidates.sort(
        key=lambda c: (-c["score"], -depths.get(c["service"], 0), c["service"])
    )
    total = sum(raw_scores.values())
    top_raw = raw_scores.get(candidates[0]["service"], 0.0) if candidates else 0.0
    confidence = round(top_raw / total, 4) if total > 0 else 0.0
    for rank, cand in enumerate(candidates, start=1):
        cand["rank"] = rank
    return candidates, confidence


# ----------------------------------------------------------------- pipeline


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _load_logs(loki, service: str, start_ns: int, end_ns: int, limit: int) -> list[dict]:
    # windowing: newest-first on the wire ("backward") so the entries pulled
    # are the ones around the incident, not the oldest lines of the window;
    # the timeline is (re)sorted ascending engine-side anyway.
    entries = loki.query_range('{service_name="%s"}' % service, start_ns, end_ns, limit=limit, direction="backward")
    logs = []
    for entry in entries:
        try:
            body = json.loads(entry["line"])
        except ValueError:
            body = {"msg": entry["line"]}
        logs.append(
            {
                "ts_ns": entry["ts_ns"],
                "ts": entry["ts_ns"] / 1e9,
                "service": service,
                "level": str(body.get("level", "INFO")).upper(),
                "msg": str(body.get("msg", entry["line"])),
                "trace_id": body.get("trace_id") or None,
                "span_id": body.get("span_id") or None,
                "duration_ms": body.get("duration_ms"),
            }
        )
    return logs


def _load_traces(tempo, service: str, cfg: dict, start_ns: int, end_ns: int) -> list[dict]:
    pull = cfg["pull"]
    try:
        found = tempo.search(
            '{resource.service.name="%s"}' % service,
            start_ns=start_ns,
            end_ns=end_ns,
            limit=pull["search_limit"],
        )
    except RuntimeError as exc:
        print(f"warn: tempo search skipped for {service}: {exc}")  # keep analyzing
        return []
    found.sort(key=lambda t: _ns(t.get("startTimeUnixNano")), reverse=True)  # newest first
    traces = []
    for hit in found[: pull["max_traces_per_service"]]:
        trace_id = hit.get("traceID") or hit.get("traceId")
        if not trace_id:
            continue
        try:
            traces.append(tempo.get_trace(trace_id))
        except RuntimeError:
            continue  # trace evicted mid-incident: skip deterministically
    return traces


def correlate(
    config: dict,
    prom,
    loki,
    tempo,
    analysis_start_s: int,
    analysis_end_s: int,
    now_s: float | None = None,
) -> dict:
    """Full pipeline: returns the incident report (JSON-serializable dict)."""
    now_s = now_s if now_s is not None else _now()
    anomalies_all = analyze(prom, analysis_start_s, analysis_end_s, config)
    if not anomalies_all:
        return {
            "incident": None,
            "timeline": [],
            "root_causes": [],
            "confidence": 0.0,
            "note": f"no anomalies detected in analysis window {analysis_start_s}..{analysis_end_s}",
        }

    anchor = min(anomalies_all, key=lambda a: (a["ts"], a["service"], a["metric"]))
    before = config["incident"]["before_s"]
    after = config["incident"]["after_s"]
    window = (anchor["ts"] - before, anchor["ts"] + after)
    window = (max(window[0], analysis_start_s), window[1])
    start_ns = int(window[0] * 1e9)
    end_ns = int(window[1] * 1e9)

    anomaly_events = [
        {
            "ts": a["ts"],
            "kind": "metric",
            "service": a["service"],
            "trace_id": None,
            "span_id": None,
            "text": f"anomaly: {a['metric']}={_format_value(a['metric'], a['value'])} (z={a['z']:.1f})",
        }
        for a in anomalies_all
        if _in_window(a, *window)
    ]

    logs: list[dict] = []
    for service in HOSTS:
        logs.extend(_load_logs(loki, service, start_ns, end_ns, config["pull"]["max_logs_per_service"]))
    logs = [e for e in logs if window[0] <= e["ts"] <= window[1]]

    traces: list[dict] = []
    trace_ids: set[str] = set()
    linked_services = {a["service"] for a in anomalies_all if _in_window(a, *window)} | {anchor["service"]}
    for service in sorted(linked_services):
        for trace in _load_traces(tempo, service, config, start_ns, end_ns):
            # searches of different services overlap heavily (one trace spans
            # the whole frontend->api->db chain); fetch each trace once
            if trace.get("trace_id") and trace["trace_id"] not in trace_ids:
                trace_ids.add(trace["trace_id"])
                traces.append(trace)
    trace_ids_all = {t["trace_id"] for t in traces if t.get("trace_id")}


    timeline: list[dict] = anomaly_events
    for log in logs:
        text = log["msg"]
        if log.get("duration_ms") is not None:
            text += f" (duration_ms={log['duration_ms']})"
        timeline.append(
            {
                "ts": log["ts"],
                "kind": "log",
                "service": log["service"],
                "trace_id": log["trace_id"],
                "span_id": log["span_id"],
                "text": f"{log['level']}: {text}",
            }
        )
    for trace in traces:
        for span in trace["spans"]:
            own_error = span["error"] and span.get("kind") != "client"
            if window[0] <= span["start_ns"] / 1e9 <= window[1] and (own_error or span.get("parent_id") is None):
                text = f"span {span['name']} ({span['duration_ns'] / 1e6:.0f}ms)"
                if own_error:
                    text += f" ERROR (http={span.get('http_status')})"
                    if span.get("status_message"):
                        text += f": {span['status_message']}"
                timeline.append(
                    {
                        "ts": span["start_ns"] / 1e9,
                        "kind": "trace",
                        "service": span["service"],
                        "trace_id": span["trace_id"],
                        "span_id": span["span_id"],
                        "text": text,
                    }
                )
    timeline.sort(key=lambda e: (e["ts"], e["kind"], e["service"], e.get("trace_id") or ""))
    cfg_cap = config["pull"]["max_timeline_events"]
    timeline = timeline[:cfg_cap]
    _link_labels(timeline, trace_ids_all)

    failing_spans = []
    service_depths: dict[str, int] = {}
    for trace in traces:
        depths = _span_depths(trace["spans"])
        for span in trace["spans"]:
            if span.get("service") and span.get("kind") in ("server", "internal"):
                service_depths[span["service"]] = max(
                    service_depths.get(span["service"], 0),
                    depths.get(span["span_id"], 0),
                )
            if span["error"] and span.get("kind") != "client":
                failing_spans.append((span, depths.get(span["span_id"], 0)))
    error_logs = [e for e in logs if e["level"] == "ERROR"]

    in_window_anomalies = [a for a in anomalies_all if _in_window(a, *window)]
    candidates, confidence = _score_root_causes(
        in_window_anomalies,
        failing_spans,
        error_logs,
        config,
        window,
        service_depths=service_depths,
    )

    return {
        "incident": {
            "analysis_window": [analysis_start_s, analysis_end_s],
            "window": [window[0], window[1]],
            "window_iso": [_iso(window[0]), _iso(window[1])],
            "anchor_anomaly": {
                "service": anchor["service"],
                "metric": anchor["metric"],
                "ts": anchor["ts"],
                "ts_iso": _iso(anchor["ts"]),
                "value": anchor["value"],
                "formatted": _format_value(anchor["metric"], anchor["value"]),
                "z": anchor["z"],
            },
            "anomalies": [
                {
                    "service": a["service"],
                    "metric": a["metric"],
                    "ts": a["ts"],
                    "ts_iso": _iso(a["ts"]),
                    "value": a["value"],
                    "formatted": _format_value(a["metric"], a["value"]),
                    "z": a["z"],
                }
                for a in anomalies_all
                if _in_window(a, *window)
            ],
            "services": sorted(linked_services),
            "max_span_depth": max((d for _, d in failing_spans), default=0),
        },
        "timeline": timeline,
        "root_causes": candidates,
        "confidence": confidence,
    }


def _now() -> float:
    return datetime.now(tz=timezone.utc).timestamp()


def timeline_view(report: dict, limit: int | None = None) -> list[dict]:
    """Public helper for the Phase 4 UI: ISO-stamped timeline."""
    items = [
        {
            "ts_iso": _iso(e["ts"]),
            "epoch": e["ts"],
            "kind": e["kind"],
            "service": e["service"],
            "label": e.get("label"),
            "trace_id": e.get("trace_id"),
            "span_id": e.get("span_id"),
            "text": e["text"],
        }
        for e in report.get("timeline", [])
    ]
    return items if limit is None else items[:limit]
