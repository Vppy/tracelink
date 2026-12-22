"""TraceLink correlation engine (Phase 3).

Pipeline (deterministic, rule-based — no ML):
1. detect metric anomalies with rolling z-scores (cpu, p95 latency, 5xx rate)
2. set an incident window around the earliest anomaly (default -5 min / +2 min)
3. pull logs and traces for the affected services inside the window
4. link events by trace_id first, then service+time proximity as fallback
5. score root-cause candidates with fixed, explainable rules (weights in
   ``correlate/engine.json``)
"""

from .engine import load_config, correlate, analyze  # noqa: F401
