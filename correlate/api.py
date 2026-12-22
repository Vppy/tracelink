"""FastAPI wrapper around the correlation engine (Phase 3).

POST /incident  -> run the pipeline over the last ``analysis_window_s``
                   seconds against the live backends.
GET  /healthz   -> liveness.

Tests inject fixture-backed clients via ``_make_clients`` (monkeypatch).
"""

from __future__ import annotations

import os
import time

from fastapi import FastAPI
from pydantic import BaseModel, Field

from . import engine

app = FastAPI(title="TraceLink correlation engine", version="0.3.0")


def _make_clients():
    """Client factory — monkeypatched by tests to serve recorded fixtures."""
    from clients.loki import LokiClient
    from clients.prometheus import PrometheusClient
    from clients.tempo import TempoClient

    return (
        PrometheusClient(os.environ.get("TL_PROM_URL", "http://localhost:19090")),
        LokiClient(os.environ.get("TL_LOKI_URL", "http://localhost:3100")),
        TempoClient(os.environ.get("TL_TEMPO_URL", "http://localhost:3200")),
    )


class IncidentRequest(BaseModel):
    analysis_window_s: int = Field(default=900, ge=60, le=3600)
    analysis_end_s: int | None = Field(
        default=None,
        description="override the window end (epoch s); default = server now",
    )
    config_path: str | None = None


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "time": time.time()}


@app.post("/incident")
def incident(req: IncidentRequest) -> dict:
    config = engine.load_config(req.config_path)
    prom, loki, tempo = _make_clients()
    end_s = req.analysis_end_s if req.analysis_end_s is not None else int(time.time())
    return engine.correlate(
        config,
        prom,
        loki,
        tempo,
        analysis_start_s=end_s - req.analysis_window_s,
        analysis_end_s=end_s,
    )
