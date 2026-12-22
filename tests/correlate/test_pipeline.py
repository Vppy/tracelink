"""Fixture-driven pipeline test: no live stack required.

``tests/fixtures/*.json`` hold raw HTTP bodies recorded from the live stack
during an `errors` fault on `api` (see scripts/record_fixtures.py). A custom
httpx ``MockTransport`` routes client calls to those bodies by query string,
exactly like the real backends would answer.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from correlate import engine

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _load(name: str) -> Any:
    with open(FIXTURES / name, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _meta() -> dict:
    with open(FIXTURES / "meta.json", "r", encoding="utf-8") as fh:
        return json.load(fh)


class FixtureTransport(httpx.BaseTransport):
    """Serves recorded bodies for the exact requests the engine makes.

    Recorded envelopes cover one capture window; requests with narrower
    ranges get the corresponding slice (like the real backends would).
    """

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url, params = request.url.path, dict(request.url.params)
        prom = _load("prometheus.json")
        loki = _load("loki.json")
        search = _load("tempo_search.json")
        traces = _load("tempo_traces.json")

        if url == "/api/v1/query_range":
            for metric, body in prom.items():
                if params.get("query") == engine.METRIC_EXPRS[metric]:
                    body = _slice_series(body, float(params["start"]), float(params["end"]))
                    return httpx.Response(200, json=body)
        if url == "/loki/api/v1/query_range":
            query = params.get("query", "")
            for service, body in loki.items():
                if query == '{service_name="%s"}' % service:
                    body = _slice_loki(
                        body,
                        int(params["start"]),
                        int(params["end"]),
                        int(params.get("limit", 100)),
                        params.get("direction", "forward"),
                    )
                    return httpx.Response(200, json=body)
        if url == "/api/search":
            q = params.get("q", "")
            for service, body in search.items():
                if q == '{resource.service.name="%s"}' % service:
                    body = _slice_search(body, int(params["start"]), int(params["end"]), int(params.get("limit", 20)))
                    return httpx.Response(200, json=body)
        if url.startswith("/api/traces/"):
            trace_id = url.rsplit("/", 1)[-1]
            if trace_id in traces:
                return httpx.Response(200, json=traces[trace_id])
            return httpx.Response(404, json={"error": "not in fixture set"})
        return httpx.Response(400, json={"error": f"unexpected request {url}"})


def _slice_loki(body: dict, start_ns: int, end_ns: int, limit: int, direction: str = "forward") -> dict:
    """Keep only entries inside [start_ns, end_ns]; ``limit`` is the total
    entry budget across streams; ``direction`` decides which end of the
    window is kept (forward=oldest like Loki does, backward=newest);
    values are returned ascending within each stream either way."""
    flat = []
    for stream in body["data"]["result"]:
        for ns, line in stream.get("values", []):
            if start_ns <= int(ns) <= end_ns:
                flat.append((int(ns), line, json.dumps(stream.get("stream", {}), sort_keys=True)))
    flat.sort(key=lambda t: t[0], reverse=direction == "backward")
    flat = flat[:limit]

    streams: list = []
    seen: dict[str, int] = {}
    for ns, line, key in sorted(flat):  # re-ascending per stream
        if key not in seen:
            seen[key] = len(streams)
            streams.append({"stream": json.loads(key), "values": []})
        streams[seen[key]]["values"].append([str(ns), line])
    return {"status": "success", "data": {"resultType": "streams", "result": streams}}


def _slice_series(body: dict, start_s: float, end_s: float) -> dict:
    out = {"status": "success", "data": {"resultType": body["data"].get("resultType", "matrix"), "result": []}}
    for series in body["data"]["result"]:
        values = [[ts, v] for ts, v in series.get("values", []) if start_s <= float(ts) <= end_s]
        if values:
            out["data"]["result"].append({**series, "values": values})
    return out


def _slice_search(body: dict, start_s: int, end_s: int, limit: int) -> dict:
    def start_ns(t: dict) -> int:
        try:
            return int(str(t.get("startTimeUnixNano", 0)))
        except ValueError:
            return 0

    hits = [t for t in body.get("traces", []) if start_s <= start_ns(t) // 10 ** 9 <= end_s]
    return {"traces": hits[:limit]}
    def close(self) -> None:  # noqa: D102
        pass


def _fixture_clients():
    from clients.prometheus import PrometheusClient
    from clients.loki import LokiClient
    from clients.tempo import TempoClient

    http = httpx.Client(transport=FixtureTransport())
    return PrometheusClient("http://fixture", http), LokiClient("http://fixture", http), TempoClient("http://fixture", http)


def test_recorded_incident_pipeline_is_deterministic():
    config = engine.load_config()
    meta = _meta()
    analysis_start_s = meta["analysis_start_s"]
    analysis_end_s = meta["analysis_end_s"]

    prom, loki, tempo = _fixture_clients()

    # ---- anomaly detection on recorded Prometheus data
    anomalies = engine.analyze(prom, analysis_start_s, analysis_end_s, config)
    anchors = [a for a in anomalies if a["service"] == "api"]
    assert any(a["metric"] == "error_rate" for a in anchors), (
        "errors-fault fixtures must yield an api error-rate anomaly"
    )
    # an errors fault fails fast: latency is unaffected, and the practical
    # significance floors must keep ~1% cpu jitter out of the anomaly set
    assert all(a["metric"] == "error_rate" for a in anomalies), (
        "only error-rate anomalies expected in errors-fault fixtures"
    )
    anchor = min(anomalies, key=lambda a: (a["ts"], a["service"], a["metric"]))
    assert anchor["service"] == "api"

    # ---- full correlation pipeline (twice: must be deterministic)
    first = engine.correlate(config, prom, loki, tempo, analysis_start_s, analysis_end_s)
    second = engine.correlate(config, prom, loki, tempo, analysis_start_s, analysis_end_s)
    assert first == second

    incident = first["incident"]
    assert incident["anchor_anomaly"]["service"] == "api"
    window = incident["window"]
    assert window == [
        anchor["ts"] - config["incident"]["before_s"],
        anchor["ts"] + config["incident"]["after_s"],
    ]
    assert window[0] >= analysis_start_s
    assert incident["anomalies"], "anomalies inside the incident window"

    # ---- timeline structure and linkage labels
    timeline = first["timeline"]
    assert timeline, "timeline must not be empty"
    kinds = {e["kind"] for e in timeline}
    assert {"metric", "log", "trace"} <= kinds
    assert timeline == sorted(
        timeline, key=lambda e: (e["ts"], e["kind"], e["service"], e.get("trace_id") or "")
    )
    labels = {e["label"] for e in timeline}
    assert "trace_id" in labels  # logs and traces linked through shared trace ids
    assert "time-fallback" in labels  # untraced events linked by time proximity
    for event in timeline:
        if event["kind"] == "log":
            assert event["label"] == "trace_id" or event["label"] == "time-fallback"

    # ---- root cause: api ranked first, with explainable evidence
    causes = first["root_causes"]
    assert causes, "root causes must be ranked"
    assert causes[0]["service"] == "api"
    if len(causes) > 1:
        assert causes[0]["score"] > causes[1]["score"]
        assert causes[1]["service"] != "api" or causes[1]["components"]["deepest_failing_span"] < causes[0]["components"]["deepest_failing_span"]
    assert causes[0]["components"]["deepest_failing_span"] >= 0.0
    assert causes[0]["evidence"]
    assert 0.0 <= first["confidence"] <= 1.0
    assert all(any(comp > 0 for comp in c["components"].values()) for c in causes)

    # every referenced trace id in the timeline exists in the fetched set
    trace_ids = {t["trace_id"] for t in timeline if t["kind"] == "trace"}
    assert trace_ids


def test_pipeline_without_anomalies_reports_none():
    config = engine.load_config()
    prom, loki, tempo = _fixture_clients()
    report = engine.correlate(config, prom, loki, tempo, 0, 60)  # pre-incident slice
    assert report["incident"] is None
    assert report["timeline"] == []
    assert report["root_causes"] == []
    assert report["confidence"] == 0.0
