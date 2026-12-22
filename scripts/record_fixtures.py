"""Record correlation-engine fixtures from the live Phase 1 lab stack.

Run ONCE (while the stack is up); afterwards all unit tests run offline from
``tests/fixtures/*.json``. Adds one real ground-truth row to faults.jsonl.

Captured (raw HTTP bodies, exactly what the engine's queries return):
- prometheus.json  : query_range envelope per metric expression
- loki.json        : query_range envelope per service (raw json log lines)
- tempo_search.json: /api/search envelope per service
- tempo_traces.json: /api/traces/<id> envelope per sampled trace
- meta.json        : analysis window (epoch s) the tests must replay

Self-checks: z-score analysis on the recorded Prometheus data must detect the
injected error/latency anomaly on api, else exits non-zero.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "lab"))

from correlate import engine
from injector.cli import inject

PROM = "http://localhost:19090"
LOKI = "http://localhost:3100"
TEMPO = "http://localhost:3200"
OUT = ROOT / "tests" / "fixtures"

ANALYSIS_WINDOW_S = 600  # capture width; fault sits at E-150 so history fits
FAULT_DURATION_S = 50
SOAK_WAIT_S = 780  # pre-fault quiet: any earlier fault decayed by window start
POST_WAIT_S = 100  # let prometheus scrape the fault + a little decay
SERVICES = ("frontend", "api", "db-service")
TRACES_PER_SERVICE = 6  # newest-N per service so the engine's newest-10 picks overlap
LOKI_LIMIT = 4000  # enough to cover the full 900s capture (~3 lines/s/service)


def _get_json(base: str, path: str, params: dict):
    url = base + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def _wait_for_stack(tries: int = 30) -> int:
    """Poll each backend's readiness endpoint; 0 = all ready, 2 = timeout."""
    endpoints = (
        (PROM, "prometheus", "/-/ready"),
        (LOKI, "loki", "/ready"),
        (TEMPO, "tempo", "/ready"),
    )
    for _ in range(tries):
        pending = []
        for base, name, path in endpoints:
            try:
                with urllib.request.urlopen(base + path, timeout=5) as resp:
                    resp.read()
            except Exception:  # noqa: BLE001
                pending.append(name)
        if not pending:
            print("backends ready:", ", ".join(n for _, n, _ in endpoints))
            return 0
        time.sleep(3)
    print("backends not ready:", ", ".join(pending))
    return 2


def main() -> int:
    status = _wait_for_stack()
    if status != 0:
        return status

    print("backends ready (soaking recent fault noise for %ss)..." % SOAK_WAIT_S)
    time.sleep(SOAK_WAIT_S)

    record = inject("api", "errors", FAULT_DURATION_S, params={"fail_rate": 1.0})
    print(f"injected errors fault {record['id']} ({record['start']} .. {record['end']})")

    analysis_end_s = int(time.time()) + FAULT_DURATION_S + POST_WAIT_S
    analysis_start_s = analysis_end_s - ANALYSIS_WINDOW_S
    print(f"analysis window: {analysis_start_s} .. {analysis_end_s} "
          f"(recording finishes in ~{FAULT_DURATION_S + POST_WAIT_S}s)")
    time.sleep(FAULT_DURATION_S + POST_WAIT_S)

    OUT.mkdir(parents=True, exist_ok=True)

    prometheus = {}
    for metric, expr in engine.METRIC_EXPRS.items():
        prometheus[metric] = _get_json(PROM, "/api/v1/query_range", {
            "query": expr, "start": analysis_start_s, "end": analysis_end_s, "step": 15,
        })
        print(f"captured prometheus {metric}: "
              f"{len(prometheus[metric]['data']['result'])} series")
    (OUT / "prometheus.json").write_text(json.dumps(prometheus))

    loki = {}
    for service in SERVICES:
        loki[service] = _get_json(LOKI, "/loki/api/v1/query_range", {
            "query": f'{{service_name="{service}"}}',
            "start": int(analysis_start_s * 1e9),
            "end": int(analysis_end_s * 1e9),
            "limit": LOKI_LIMIT,
            "direction": "forward",
        })
        n = sum(len(s.get("values", [])) for s in loki[service]["data"]["result"])
        print(f"captured loki {service}: {n} lines")
    (OUT / "loki.json").write_text(json.dumps(loki))

    tempo_search = {}
    trace_bodies = {}
    for service in ("api", "frontend"):
        tempo_search[service] = _get_json(TEMPO, "/api/search", {
            "q": f'{{resource.service.name="{service}"}}',
            "start": analysis_start_s,  # tempo search API takes unix seconds
            "end": analysis_end_s,
            "limit": 30,
        })
        hits = sorted(
            tempo_search[service].get("traces", []),
            key=lambda t: int(t.get("startTimeUnixNano", 0)),
            reverse=True,
        )  # engine pulls the newest max_traces_per_service first
        print(f"captured tempo search {service}: {len(hits)} traces")
        for hit in hits[:TRACES_PER_SERVICE]:
            trace_id = hit.get("traceID")
            if trace_id and trace_id not in trace_bodies:
                trace_bodies[trace_id] = _get_json(TEMPO, f"/api/traces/{trace_id}", {})
    (OUT / "tempo_search.json").write_text(json.dumps(tempo_search))
    (OUT / "tempo_traces.json").write_text(json.dumps(trace_bodies))
    print(f"captured {len(trace_bodies)} full trace bodies")

    meta = {
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "analysis_start_s": analysis_start_s,
        "analysis_end_s": analysis_end_s,
        "fault": record,
        "note": "recorded during an errors fault on api (fail_rate=1.0)",
    }
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2))

    # ---- self-check: the recorded data must reproduce the incident signal
    class _StaticProm:
        """Minimal client stand-in serving the recorded raw envelopes."""

        def __init__(self, bodies):
            self._bodies = bodies

        def query_range(self, expr, start_s, end_s, step_s=15):
            out = []
            for metric, body in self._bodies.items():
                if expr != engine.METRIC_EXPRS[metric]:
                    continue
                for item in body["data"]["result"]:
                    values = [(float(ts), float(v)) for ts, v in item.get("values", [])]
                    out.append({"metric": dict(item.get("metric", {})), "values": values})
            return out

    config = engine.load_config()
    anomalies = engine.analyze(_StaticProm(prometheus), analysis_start_s, analysis_end_s, config)
    report = [f"{a['service']}:{a['metric']}@{a['ts']} z={a['z']:.0f}" for a in anomalies]
    print("self-check anomalies:", report or "NONE")
    if not any(a["service"] == "api" and a["metric"] == "error_rate" for a in anomalies):
        print("FAIL: expected an api error-rate anomaly in recorded data")
        return 1
    if any(a["metric"] in ("cpu_percent", "p95_latency_s") for a in anomalies):
        print("FAIL: noise leaked into the anomaly set (min_delta floors too loose)")
        return 1
    print("fixtures written to", OUT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
