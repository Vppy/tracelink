"""Sample incident reports shared by UI tests (no live engine needed)."""

from __future__ import annotations


def sample_report() -> dict:
    return {
        "incident": {
            "analysis_window": [1000, 2000],
            "window": [1200, 1620],
            "window_iso": ["2026-10-23T12:00:00.000Z", "2026-10-23T12:07:00.000Z"],
            "anchor_anomaly": {
                "service": "api",
                "metric": "error_rate",
                "ts": 1792756830.0,
                "ts_iso": "2026-10-23T12:00:30.000Z",
                "value": 0.9,
                "formatted": "0.900/s",
                "z": 999.0,
            },
            "anomalies": [
                {
                    "service": "api",
                    "metric": "error_rate",
                    "ts": 1792756830.0,
                    "ts_iso": "2026-10-23T12:00:30.000Z",
                    "value": 0.9,
                    "formatted": "0.900/s",
                    "z": 999.0,
                },
                {
                    "service": "frontend",
                    "metric": "error_rate",
                    "ts": 1792756830.0,
                    "ts_iso": "2026-10-23T12:00:30.000Z",
                    "value": 0.9,
                    "formatted": "0.900/s",
                    "z": 999.0,
                },
            ],
            "services": ["api", "frontend"],
            "max_span_depth": 1,
        },
        "timeline": [
            {
                "ts": 1792756830.0,
                "kind": "metric",
                "service": "api",
                "trace_id": None,
                "span_id": None,
                "text": "anomaly: error_rate=0.900/s (z=999.0)",
                "label": "metric",
            },
            {
                "ts": 1792756831.0,
                "kind": "log",
                "service": "api",
                "trace_id": "abc123",
                "span_id": "s1",
                "text": "ERROR: charge.failed",
                "label": "trace_id",
            },
            {
                "ts": 1792756832.0,
                "kind": "trace",
                "service": "frontend",
                "trace_id": "abc123",
                "span_id": "s2",
                "text": "span GET /checkout (40ms) ERROR (http=500)",
                "label": "trace_id",
            },
            {
                "ts": 1792756833.0,
                "kind": "log",
                "service": "api",
                "trace_id": None,
                "span_id": None,
                "text": "INFO: charge.start",
                "label": "time-fallback",
            },
        ],
        "root_causes": [
            {
                "rank": 1,
                "service": "api",
                "score": 0.85,
                "components": {
                    "earliest_anomaly": 1.0,
                    "deepest_failing_span": 1.0,
                    "error_log_density": 0.5,
                },
                "evidence": [
                    "earliest anomaly in window: error_rate=0.900/s (z>=3.0)",
                    "deepest failing span depth=1/1 (POST /api/charge)",
                ],
            },
            {
                "rank": 2,
                "service": "frontend",
                "score": 0.55,
                "components": {
                    "earliest_anomaly": 1.0,
                    "deepest_failing_span": 0.0,
                    "error_log_density": 0.5,
                },
                "evidence": ["anomaly at +1s after earliest: error_rate=0.900/s (z>=3.0)"],
            },
        ],
        "confidence": 0.6071,
    }
