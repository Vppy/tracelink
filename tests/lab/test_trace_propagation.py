"""W3C propagation + service behavior without the lab stack."""

import httpx
from fastapi.testclient import TestClient

import common
from opentelemetry import trace
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

common.setup_tracing()  # idempotent; needed when only this module runs


def _records(stream):
    import json

    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def test_httpx_injects_w3c_traceparent():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["traceparent"] = request.headers.get("traceparent")
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    HTTPXClientInstrumentor().instrument_client(client)
    tracer = trace.get_tracer("tests.hx")
    with tracer.start_as_current_span("outbound") as span:
        expected = format(span.get_span_context().trace_id, "032x")
        client.post("http://upstream.invalid/api", json={})

    traceparent = captured.get("traceparent")
    assert traceparent is not None, "instrumented httpx client must add traceparent"
    assert traceparent.split("-")[1] == expected


def test_frontend_logs_and_response_share_trace_id(json_capture, monkeypatch):
    import frontend

    async def fake_call_api(client, tier, q):
        return httpx.Response(200, json={"charged": True, "total": 3})

    monkeypatch.setattr(frontend, "call_api", fake_call_api)

    incoming_trace = "11223344556677889900aabbccddeeff"
    incoming_span = "1122334455667788"
    with TestClient(frontend.app) as client:
        resp = client.get(
            "/checkout",
            params={"tier": "premium"},
            headers={"traceparent": f"00-{incoming_trace}-{incoming_span}-01"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["trace_id"] == incoming_trace  # context was extracted
    assert resp.headers.get("X-Trace-Id") == incoming_trace

    records = [r for r in _records(json_capture) if r["trace_id"] == incoming_trace]
    msgs = [r["msg"] for r in records]
    assert "checkout.start" in msgs and "checkout.complete" in msgs
    assert all(r["service"] == common.SERVICE_NAME for r in records)


def test_frontend_surfaces_upstream_failure(json_capture, monkeypatch):
    import frontend

    async def failing_call_api(client, tier, q):
        return httpx.Response(500, json={"error": "injected_error_fault"})

    monkeypatch.setattr(frontend, "call_api", failing_call_api)
    with TestClient(frontend.app) as client:
        resp = client.get("/checkout")

    assert resp.status_code == 500  # upstream status is propagated to the caller
    records = _records(json_capture)
    assert any(r["msg"] == "checkout.upstream_declined" and r["level"] == "ERROR" for r in records)


def test_db_query_returns_rows_and_logs(json_capture, monkeypatch):
    import db_service

    monkeypatch.setenv("TL_DB_BASE_MS", "1")
    with TestClient(db_service.app) as client:
        resp = client.get("/db/query", params={"q": "laptop"})

    assert resp.status_code == 200
    body = resp.json()
    assert len(body["rows"]) == 3 and body["rows"][0]["item"].startswith("laptop")
    records = [r for r in _records(json_capture) if r["msg"] == "query.complete"]
    assert records and records[-1]["rows"] == 3
    assert resp.json()["trace_id"] == records[-1]["trace_id"]
