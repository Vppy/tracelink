"""FastAPI endpoint tests (POST /incident) against recorded fixtures."""

import pytest
from fastapi.testclient import TestClient

from tests.correlate.test_pipeline import _fixture_clients, _meta


@pytest.fixture()
def client(monkeypatch):
    import correlate.api as api

    prom, loki, tempo = _fixture_clients()
    monkeypatch.setattr(api, "_make_clients", lambda: (prom, loki, tempo))
    return TestClient(api.app)


def test_healthz(client):
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


def test_incident_endpoint_returns_full_report(client):
    meta = _meta()
    resp = client.post(
        "/incident",
        json={
            "analysis_window_s": int(meta["analysis_end_s"] - meta["analysis_start_s"]),
            "analysis_end_s": meta["analysis_end_s"],
        },
    )
    assert resp.status_code == 200
    report = resp.json()
    assert report["incident"]["anchor_anomaly"]["service"] == "api"
    assert report["root_causes"][0]["service"] == "api"
    assert report["timeline"] and report["confidence"]


def test_incident_endpoint_defaults_to_now(client):
    resp = client.post("/incident", json={"analysis_window_s": 3600})
    assert resp.status_code == 200
    report = resp.json()
    # window defaults to server-now; fixtures (a past capture) may or may not
    # fall inside depending on wall clock -> assert the response shape only
    assert {"incident", "timeline", "root_causes", "confidence"} <= set(report)


def test_incident_endpoint_without_anomalies_is_none(client):
    resp = client.post("/incident", json={"analysis_window_s": 60})
    assert resp.status_code == 200
    report = resp.json()
    assert report["incident"] is None
    assert report["confidence"] == 0.0


def test_incident_endpoint_validates_window(client):
    resp = client.post("/incident", json={"analysis_window_s": 10})  # below ge=60
    assert resp.status_code == 422
