"""Phase 4: pure view-model helpers used by the Streamlit app."""

from tests.ui.report_samples import sample_report
from ui import view


def test_summary_of_detected_incident():
    s = view.summary(sample_report())
    assert s["detected"] is True
    assert s["top_service"] == "api"
    assert s["top_score"] == 0.85
    assert s["confidence"] == 0.6071
    assert s["anchor_service"] == "api" and s["anchor_metric"] == "error_rate"
    assert s["anchor_value"] == "0.900/s"
    assert s["anchor_ts"] == "2026-10-23T12:00:30.000Z"
    assert s["window"] == ["2026-10-23T12:00:00.000Z", "2026-10-23T12:07:00.000Z"]
    assert s["services"] == ["api", "frontend"]
    assert s["anomaly_count"] == 2
    assert s["event_count"] == 4


def test_summary_without_incident():
    s = view.summary({"incident": None, "timeline": [], "root_causes": [], "note": "no anomalies"})
    assert s["detected"] is False
    assert s["note"] == "no anomalies"
    assert s["top_service"] is None
    assert view.summary(None)["detected"] is False


def test_root_cause_rows_and_evidence():
    report = sample_report()
    rows = view.root_cause_rows(report)
    assert [r["service"] for r in rows] == ["api", "frontend"]
    assert rows[0]["rank"] == 1 and rows[0]["score"] == 0.85
    assert rows[0]["earliest_anomaly"] == 1.0
    assert rows[0]["deepest_failing_span"] == 1.0
    assert rows[0]["error_log_density"] == 0.5
    assert rows[1]["deepest_failing_span"] == 0.0

    ev = view.evidence_lines(report)
    assert len(ev) == 3
    assert ev[0].startswith("#1 api: earliest anomaly")
    # defensive: empty report
    assert view.root_cause_rows({}) == []
    assert view.evidence_lines(None) == []


def test_timeline_filters_are_deterministic_and_combined():
    items = view.timeline_items(sample_report())
    assert len(items) == 4
    assert view.filter_timeline(items) == items

    logs = view.filter_timeline(items, kinds=["log"])
    assert [i["text"] for i in logs] == ["ERROR: charge.failed", "INFO: charge.start"]

    api_logs = view.filter_timeline(items, kinds=["log"], services=["api"])
    assert len(api_logs) == 2
    frontend = view.filter_timeline(items, services=["frontend"])
    assert len(frontend) == 1 and frontend[0]["kind"] == "trace"

    by_label = view.filter_timeline(items, labels=["time-fallback"])
    assert len(by_label) == 1 and by_label[0]["trace_id"] is None

    by_trace = view.filter_timeline(items, trace_id="ABC")
    assert [i["kind"] for i in by_trace] == ["log", "trace"]
    assert view.filter_timeline(items, trace_id="missing") == []

    by_text = view.filter_timeline(items, text="charge.failed")
    assert len(by_text) == 1
    combined = view.filter_timeline(items, kinds=["log"], services=["api"], text="charge.start")
    assert len(combined) == 1 and combined[0]["label"] == "time-fallback"


def test_timeline_rows_shape():
    items = view.timeline_items(sample_report())
    rows = view.timeline_rows(items)
    assert len(rows) == 4
    assert rows[0] == {
        "ts": "2026-10-23T12:00:30.000Z",
        "kind": "metric",
        "service": "api",
        "link": "metric",
        "trace_id": "",
        "event": "anomaly: error_rate=0.900/s (z=999.0)",
    }
    assert rows[1]["trace_id"] == "abc123"


def test_timeline_buckets_count_by_kind():
    items = view.timeline_items(sample_report())
    buckets = view.timeline_buckets(items, bucket_s=15)
    # 1230..1233 all fall in the 1228? no: 1230//15*15 = 1230 -> one bucket
    assert len(buckets) == 1
    b = buckets[0]
    assert b["metric"] == 1 and b["log"] == 2 and b["trace"] == 1
    assert b["bucket"].endswith("Z")

    # widen the range: 1233 with 1s buckets -> two buckets 1230..1233
    small = view.timeline_buckets(items, bucket_s=1)
    assert [x["bucket"] for x in small] == sorted(x["bucket"] for x in small)
    assert sum(x["log"] for x in small) == 2
    assert sum(x["metric"] for x in small) == 1
    assert sum(x["trace"] for x in small) == 1
    assert len(small) == 4


def test_timeline_buckets_empty():
    assert view.timeline_buckets([]) == []
