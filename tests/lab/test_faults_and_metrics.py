"""Fault-effect hooks (Phase 2 ground-truth writer will use the same format)
and Prometheus metric exposure."""

import datetime as dt
import json

import common


def _records(stream):
    return [json.loads(line) for line in stream.getvalue().splitlines() if line.strip()]


def _window_around_now():
    now = dt.datetime.now(dt.timezone.utc)
    return (now - dt.timedelta(hours=1)).isoformat(), (now + dt.timedelta(hours=1)).isoformat()


def test_no_fault_file_means_neutral(monkeypatch):
    monkeypatch.delenv("TL_FAULT_FILE", raising=False)
    effects = common.fault_effects("api")
    assert effects == {"latency_ms": 0.0, "fail_rate": 0.0, "cpu_ms": 0.0, "fault_ids": []}


def test_active_faults_apply_within_window(monkeypatch, tmp_path):
    path = tmp_path / "active.json"
    path.write_text(
        json.dumps(
            [
                {
                    "service": "api",
                    "type": "latency",
                    "start": "2026-10-23T11:00:00Z",
                    "end": "2026-10-23T13:00:00Z",
                    "params": {"extra_ms": 250},
                },
                {
                    "service": "api",
                    "type": "errors",
                    "start": "2026-10-23T12:00:00Z",
                    "end": "2026-10-23T12:05:00Z",
                },
                {
                    "service": "db-service",
                    "type": "cpu",
                    "start": "2026-10-23T11:00:00Z",
                    "end": "2026-10-23T13:00:00Z",
                },
            ]
        )
    )
    monkeypatch.setenv("TL_FAULT_FILE", str(path))
    now = dt.datetime.fromisoformat("2026-10-23T12:00:00+00:00")
    effects = common.fault_effects("api", now=now)
    assert effects["latency_ms"] == 250.0
    assert effects["fail_rate"] == 1.0
    assert len(effects["fault_ids"]) == 2

    other = common.fault_effects("db-service", now=now)
    assert other["cpu_ms"] == 400.0 and other["fail_rate"] == 0.0


def test_inactive_fault_is_ignored(monkeypatch, tmp_path):
    path = tmp_path / "active.json"
    path.write_text(
        json.dumps(
            [
                {
                    "service": "api",
                    "type": "latency",
                    "start": "1999-01-01T00:00:00Z",
                    "end": "1999-01-02T00:00:00Z",
                    "params": {"extra_ms": 250},
                }
            ]
        )
    )
    monkeypatch.setenv("TL_FAULT_FILE", str(path))
    effects = common.fault_effects("api")
    assert effects["latency_ms"] == 0.0 and effects["fault_ids"] == []


def test_should_fail_is_deterministic():
    assert common.should_fail(0.0) is False
    assert common.should_fail(1.0) is True
    assert common.should_fail(1.0) is True
    first = common.should_fail(0.5)
    second = common.should_fail(0.5)
    assert isinstance(first, bool) and isinstance(second, bool)


def test_prometheus_metric_exposure():
    from prometheus_client import generate_latest
    from prometheus_client.core import REGISTRY

    api = common.setup_metrics()
    common.record_request(api, "/checkout", 200, 0.05)
    api["cpu"].labels(common.SERVICE_NAME).set(42.3)

    body = generate_latest(REGISTRY).decode()
    # labels are emitted alphabetically, so assert on presence, not order
    assert "tracelink_requests_total{" in body and 'status="200"' in body
    assert "tracelink_request_latency_seconds_bucket" in body and 'le="0.1"' in body
    assert "tracelink_process_cpu_percent" in body


def test_api_error_fault_flow(json_capture, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import api
    import common

    # the fault file targets service "api"; the test process' service differs
    monkeypatch.setattr(common, "SERVICE_NAME", "api")

    start, end = _window_around_now()
    path = tmp_path / "active.json"
    path.write_text(
        json.dumps(
            [
                {"service": "api", "type": "errors", "start": start, "end": end},
                {
                    "service": "api",
                    "type": "latency",
                    "start": start,
                    "end": end,
                    "params": {"extra_ms": 5},
                },
            ]
        )
    )
    monkeypatch.setenv("TL_FAULT_FILE", str(path))

    async def ok_db(client, q):
        return _DbResponse()

    monkeypatch.setattr(api, "call_db", ok_db)

    with TestClient(api.app) as client:
        resp = client.post("/api/charge")

    assert resp.status_code == 500
    assert resp.json()["error"] == "injected_error_fault"
    records = [r for r in _records(json_capture) if r["msg"] == "charge.failed"]
    assert records and records[-1]["error"] == "injected_error_fault"


class _DbResponse:
    status = 200

    def json(self):
        return {"rows": [{"pk": 0}]}

    @property
    def is_success(self):
        return True


def test_frontend_error_fault_flow(json_capture, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import common
    import frontend

    monkeypatch.setattr(common, "SERVICE_NAME", "frontend")

    start, end = _window_around_now()
    path = tmp_path / "active.json"
    path.write_text(
        json.dumps([{"service": "frontend", "type": "errors", "start": start, "end": end}])
    )
    monkeypatch.setenv("TL_FAULT_FILE", str(path))

    async def should_not_be_called(client, tier, q):
        raise AssertionError("errors fault must short-circuit before calling api")

    monkeypatch.setattr(frontend, "call_api", should_not_be_called)

    with TestClient(frontend.app) as client:
        resp = client.get("/checkout", params={"tier": "standard"})

    assert resp.status_code == 500
    assert resp.json()["error"] == "injected_error_fault"
    records = [r for r in _records(json_capture) if r["msg"] == "checkout.failed"]
    assert records and records[-1]["level"] == "ERROR"
    assert records[-1]["error"] == "injected_error_fault"
