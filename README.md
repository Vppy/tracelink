# TraceLink
> Reconstruct incidents into one ranked causal timeline from metrics + logs + traces. No ML: deterministic, explainable, measurable.

## Status: Phase 3 (correlation engine) — see "Phases" below.

## Architecture (Phase 1 lab)

```
                       ┌──────────────────────────────────────────────────────┐
                       │                      lab/ docker-compose             │
   curl / loadgen      │                                                      │
        │              │  ┌──────────┐    HTTP (W3C traceparent)              │
        ▼              │  │ frontend │───────────────┐                        │
  localhost:18080       │  └────┬─────┘ (httpx)       ▼                        │
        │              │       │              ┌────┴─────┐                  │
        │  metrics     │       │              │   api    │──────────────┐   │
        │  pull :9091  │       │              └────┬─────┘              ▼   │
        │              │       │                   │             ┌────┴────┐│
        │              │       │         HTTP      │             │db-service│
        │              │       ▼                   │             └────┬────┘│
        │              │   ┌──────────────────────┴──────────────────┐    │    │
        │              │   │ signals from all 3 services:            │    │    │
        │              │   │  traces : OTLP gRPC ─► otel-collector ─►│Tempo
        │              │   │  logs   : OTLP gRPC ─► otel-collector ─►│Loki
        │              │   └─────────────────────────────────────────┘    │    │
        │              │            ▲                        ▲            │    │
        │              │  ┌─────────┴────────┐   ┌───────────┴─────────┐  │    │
        └──────────────┼─►│  prometheus      │   │ grafana :13000      │  │    │
                       │  │  scrapes :9091   │   │ dashboards+explore  │  │    │
                       │  └──────────────────┘   └─────────────────────┘  │    │
                       └──────────────────────────────────────────────────────┘
```

Signal flows (per decision, Phase 1):

| Signal | Emit | Transport | Store | Query (Phase 3) |
|---|---|---|---|---|
| Metrics | `prometheus_client` on each service `:9091/metrics` | Prometheus **pull** scrape (5s) | Prometheus | `http://prometheus:9090` HTTP API |
| Traces | OpenTelemetry SDK (W3C propagation between services) | OTLP gRPC → collector | Tempo | `http://tempo:3200` HTTP API |
| Logs | app logs **one structured JSON line per record** (stdout + OTLP) | OTLP gRPC → collector → Loki **native OTLP** | Loki | `http://loki:3100` LogQL |

Explicitly **not** dependent on the computer host's Docker logging driver: the demo app ships its own
logs via OTLP, so the JSON line stored in Loki is byte-identical to the JSON line the app printed.

## Phase 2 — fault injector

Run on the host (stdlib only, no dependencies):

```bash
cd tracelink/lab
python3 -m injector.cli inject --service api --fault cpu     --duration 60            # blocking
python3 -m injector.cli inject --service api --fault latency --duration 60 --no-wait  # fire-and-forget
python3 -m injector.cli inject --service api --fault errors  --duration 60 --fail-rate 1.0
```

- `stdout` emits exactly one machine-readable JSON record per injection (the ground-truth line).
- Fault windows are written to `lab/state/active_faults.json` (bind-mounted into all services; they
  re-read it per request) and are pruned automatically when expired — no cleanup step needed.
- Ground truth is appended to `faults.jsonl` (repo root):

```json
{"id":"api-latency-1769217600000","service":"api","type":"latency","start":"2026-10-23T12:00:00.000Z","end":"2026-10-23T12:01:00.000Z","params":{"extra_ms":400}}
```

Observed effects (all services keep applying faults while the window is live):
- `latency`: +`extra_ms` per request → p95-latency, log `duration_ms`, trace span durations move up.
- `errors`: `fail_rate` of requests return simulated 500s → 5xx counters, ERROR log lines (`charge.failed`), error spans (`status=error`) in Tempo.
- `cpu`: `cpu_ms` busy-loop per request → `tracelink_process_cpu_percent` gauge, log/trace durations, and CPU panel move up.

Automated acceptance: `bash scripts/verify_phase2.sh` (~4 min, requires Phase 1 stack up).

## Phase 3 — correlation engine

```
clients/          Prom / Loki / Tempo HTTP clients (transport-injectable httpx)
correlate/
  engine.py       z-score anomaly detection -> incident window -> log/trace pulls
                  -> timeline linking -> rule-based scoring (no ML)
  engine.json     thresholds, window sizes, pull caps, scoring weights
  api.py          FastAPI wrapper
```

Endpoint:

```bash
cd tracelink
uvicorn correlate.api:app --host 127.0.0.1 --port 18600
curl -sX POST localhost:18600/incident -H 'content-type: application/json' \
     -d '{"analysis_window_s": 900}'
```

Response (abridged):

```json
{
  "incident": {"anchor_anomaly": {"service": "api", "metric": "error_rate", ...},
                "window": [i_start, i_end], "services": ["api", "frontend"]},
  "timeline": [ {"ts": "...", "kind": "metric|log|trace", "service": "...",
                  "label": "trace_id|time-fallback|metric", "trace_id": "...", "text": "..."} ],
  "root_causes": [ {"rank": 1, "service": "api", "score": 0.85,
                     "components": {"earliest_anomaly": 1.0, "deepest_failing_span": 1.0,
                                    "error_log_density": 0.57},
                     "evidence": ["deepest failing span depth=1/1 (POST /api/charge, fault injected)"] } ],
  "confidence": 0.61
}
```

Pipeline semantics (all deterministic, explainable in `evidence` strings):

1. **Anomaly detection** — rolling z-score (window 12 points @15s step, z ≥ 3.0,
   cooldown 60 s so one sustained fault = one anomaly/metric) on per-service
   cpu%, p95 latency, 5xx rate. A spike must ALSO be practically significant
   (min_delta per metric in `engine.json`) so ~1% cpu jitter against a ~0%
   baseline is not flagged. An errors fault fails fast and intentionally does
   not move p95 latency.
2. **Incident window** — anchored on the earliest anomaly (tie-break
   alphabetical by service), default **-5 min / +2 min**.
3. **Pulls** — per-service logs (LogQL by service_name, capped) and traces
   (TraceQL search + `get_trace`, newest-first, capped) for services with
   in-window anomalies; a failing search for one service does not abort the
   analysis.
4. **Linking** — logs/traces sharing a trace_id are linked `trace_id`; logs
   whose trace id wasn't pulled fall back to `time-fallback` (same service,
   inside the window). Metric events are the anchor (`metric` label).
5. **Scoring** — fixed weights (in `engine.json`; 0.4/0.3/0.3): earliest
   anomaly (normalized lag in window), deepest failing span depth in the
   trace tree (SERVER/INTERNAL spans only — a client span error belongs to
   the downstream callee), ERROR log line share. Confidence = top score / Σ
   scores. Every candidate ships its evidence strings.

Unit tests use **recorded fixtures** (raw HTTP bodies captured from the live
stack by `scripts/record_fixtures.py`, committed under `tests/fixtures/`) —
`pytest -q tests` needs no lab stack. `POST /incident` is tested through the
FastAPI TestClient with fixture-backed transport.

## Run the lab

```bash
cd tracelink
docker compose -f lab/docker-compose.yml up -d --build
sleep 15   # or run scripts/verify_phase1.sh which waits and checks everything
```

| URL | What |
|---|---|
| http://localhost:13000 | Grafana (admin / admin) — "TraceLink Overview" dashboard pre-provisioned |
| http://localhost:18080/checkout | demo request (returns `trace_id`, also `X-Trace-Id` header) |
| http://localhost:18081/api/charge | api |
| http://localhost:18082/db/query | db-service |
| http://localhost:19090 | Prometheus UI |
| http://localhost:3100 | Loki HTTP API |
| http://localhost:3200 | Tempo HTTP API |
| http://localhost:4317/4318 | OTel Collector (gRPC / HTTP OTLP) |

A load generator (`loadgen`, 1 req/s, every 4th request uses `tier=premium` → 150 ms extra in `api`)
produces continuous deterministic traffic so dashboards are never empty.

## Phase 1 acceptance walkthrough

1. `curl http://localhost:18080/checkout` → note `"trace_id": "..."`
2. Grafana → dashboard **TraceLink Overview**:
   - *Metrics* panels: p95 latency / 5xx rate / process CPU per service.
   - *Logs* panel: raw structured JSON lines with `service`, `level`, `ts`, `trace_id`.
   - Click a `trace_id` in the logs panel → Tempo opens the same trace (datasource derived field).
3. Explore → Tempo → `{resource.service.name="frontend"}` or paste the trace id from step 1 →
   waterfall shows `frontend → api → db-service`.
4. Or run the scripted version (ends exit 0 only if all acceptance probes pass):
   ```bash
   bash scripts/verify_phase1.sh
   ```

## Structured log contract (used by Phase 3 engine)

Exactly one JSON object per line, compact (`json.dumps(separators=(",",":"))`):

```json
{"ts":"2026-10-23T12:34:56.789Z","level":"INFO","service":"api","msg":"charge.complete","trace_id":"8f3e...","span_id":"4a1b...","route":"/api/charge","duration_ms":42,"tier":"standard"}
```

| field | meaning |
|---|---|
| `ts` | ISO-8601 UTC, millisecond precision, `Z` |
| `level` | DEBUG/INFO/WARNING/ERROR |
| `service` | `frontend` \| `api` \| `db-service` |
| `msg` | event name of the line |
| `trace_id` | 32 hex chars; 64 zeros when no span is active |
| `span_id` | 16 hex chars; 16 zeros when no span is active |
| extras | e.g. `route`, `status`, `duration_ms`, `tier`, `upstream_status`, `fault_ids` |

## Metric catalogue

| metric | type | labels |
|---|---|---|
| `tracelink_requests_total` | counter | `service`, `route`, `status` ("200"/"500"/"502") |
| `tracelink_request_latency_seconds` | histogram (s) | `service` |
| `tracelink_process_cpu_percent` | gauge (psutil process CPU %) | `service` |

Histogram buckets (s): 0.005 0.01 0.025 0.05 0.1 0.25 0.5 1 2.5 5 10.

## Pinned versions

Images: `python:3.11-slim`, `otel/opentelemetry-collector-contrib:0.115.1` (0.116.0 image was
corrupt when downloaded on this host; 0.115.1 verified working), `grafana/tempo:2.6.1`,
`grafana/loki:3.3.2`, `prom/prometheus:v3.0.1`, `grafana/grafana:11.4.0`.
Python deps pinned in `lab/app/requirements.txt` (the engine reuses the same pins through the
root `requirements.txt`).

## Tests

```bash
pip install -r requirements-dev.txt   # run on any python >= 3.11 (host may need conda env; CI uses 3.11)
pytest -q tests
```

## Layout

```
lab/                 docker-compose.yml + config/ (prometheus, tempo, loki, collector, grafana) + app/ (demo services)
lab/injector/        Phase 2 CLI (host python, stdlib only): state.py + cli.py
lab/state/           fault state dir (bind-mounted into services; active_faults.json)
clients/             Phase 3 HTTP clients: prometheus.py, loki.py, tempo.py
correlate/           Phase 3 engine: engine.py + engine.json (weights) + api.py (FastAPI)
tests/               pytest without the lab stack; correlate fixtures in tests/fixtures/
scripts/             verify_phase1/2.sh, record_fixtures.py, (Phase 5: eval scripts)
ui/ eval/            (Phases 4-5)
faults.jsonl         append-only ground truth (Phase 2 injector appends; Phase 5 reads)
```

## Query the engine

```bash
docker run -d --rm --name tracelink-engine --network host -v "$PWD:/work" -w /work \
  python:3.11-slim sh -c "pip install -r requirements.txt && uvicorn correlate.api:app --host 0.0.0.0 --port 18600"
curl -sX POST localhost:18600/incident -H 'content-type: application/json' -d '{"analysis_window_s": 900}'
```

`analysis_end_s` (integer epoch) optionally pins the window end for replay/evaluation.

## Phases

- [x] **P1 lab** — compose stack, 3 instrumented services, JSON logs with trace_id, provisioned Grafana.
- [x] **P2 fault injector** — `inject --service api --fault cpu|latency|errors --duration 60`, ground truth `faults.jsonl`.
- [ ] **P3 correlation engine** — FastAPI, clients for Prom/Loki/Tempo, anomaly → window → link by trace_id (+time fallback) → scored timeline. *(in progress)*
- [ ] **P4 UI** — Streamlit timeline + top root cause.
- [ ] **P5 evaluation** — N injections vs ground truth: top-1/top-3 accuracy, time-to-diagnosis, timestamp-only baseline.
