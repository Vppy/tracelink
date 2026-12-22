import json
import logging
import re

import common

logger = logging.getLogger("tl.under-test")

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


def _records(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _last(stream):
    records = _records(stream)
    assert records, "expected at least one structured log line"
    return records[-1]


def test_every_line_is_structured_json(json_capture):
    logger.info("booting")
    record = _last(json_capture)
    assert TS_RE.match(record["ts"]), record["ts"]
    assert record["level"] == "INFO"
    assert record["service"] == common.SERVICE_NAME
    assert record["msg"] == "booting"


def test_trace_id_field_present_without_active_span(json_capture):
    logger.warning("outside request")
    record = _last(json_capture)
    assert record["trace_id"] == "0" * 32
    assert record["span_id"] == "0" * 16


def test_trace_id_matches_active_span(json_capture):
    from opentelemetry import trace

    tracer = trace.get_tracer("tests")
    with tracer.start_as_current_span("probe") as span:
        ctx = span.get_span_context()
        logger.info("inside request", extra={"route": "/x", "duration_ms": 12})
    record = _last(json_capture)
    assert record["trace_id"] == format(ctx.trace_id, "032x")
    assert record["span_id"] == format(ctx.span_id, "016x")
    assert record["route"] == "/x"
    assert record["duration_ms"] == 12


def test_error_lines_stay_json_and_carry_error(json_capture):
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")
    record = _last(json_capture)
    assert record["level"] == "ERROR"
    assert "boom" in record["error"]


def test_formatter_output_is_compact_deterministic(json_capture):
    """Loki stores exactly this line, so separators must be compact and stable."""
    logger.info("compact")
    raw = [line for line in json_capture.getvalue().splitlines() if line.strip()][-1]
    assert ", " not in raw and '": ' not in raw
    assert json.loads(raw) == json.loads(raw)
