"""Unit tests for linking (trace_id first, time-fallback) and the timeline."""

from correlate import engine


def _event(ts, kind, service, trace_id=None):
    return {
        "ts": ts,
        "kind": kind,
        "service": service,
        "trace_id": trace_id,
        "span_id": None,
        "text": f"{kind} on {service}",
    }


def test_logs_with_fetched_trace_ids_get_trace_id_label():
    events = [
        _event(100.0, "trace", "api", trace_id="T1"),
        _event(100.5, "log", "api", trace_id="T1"),
        _event(101.0, "trace", "api", trace_id="T2"),
    ]
    engine._link_labels(events, {"T1", "T2"})
    assert events[0]["label"] == "trace_id"
    assert events[1]["label"] == "trace_id"
    assert events[2]["label"] == "trace_id"


def test_log_without_matchable_trace_id_falls_back_to_time():
    events = [
        _event(100.0, "trace", "api", trace_id="T1"),
        _event(100.5, "log", "api", trace_id="T999"),  # trace not in fetched set
        _event(100.7, "log", "api", trace_id=None),  # no trace id at all
        _event(98.0, "metric", "api"),
    ]
    engine._link_labels(events, {"T1"})
    assert events[1]["label"] == "time-fallback"
    assert events[2]["label"] == "time-fallback"
    assert events[3]["label"] == "metric"  # anchor event


def test_span_depths_walks_parent_chain():
    spans = [
        {"span_id": "root", "parent_id": None, "service": "frontend", "name": "GET /checkout"},
        {"span_id": "api", "parent_id": "root", "service": "api", "name": "POST /api/charge"},
        {"span_id": "db", "parent_id": "api", "service": "db-service", "name": "GET /db/query"},
        {"span_id": "orphan", "parent_id": "missing", "service": "x", "name": "?"},
    ]
    depths = engine._span_depths(spans)
    assert depths["root"] == 0
    assert depths["api"] == 1
    assert depths["db"] == 2
    assert depths["orphan"] == 0  # unknown parent treated as root
