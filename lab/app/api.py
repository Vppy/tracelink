"""TraceLink demo service: api (middle tier).

POST /api/charge  ->  db-service:8020 /db/query
Adds 150 ms of deterministic work for tier=premium so p95 latency has shape.
Fault hooks (Phase 2) can add latency, burn CPU or force 5xx on this service.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import httpx
import uvicorn
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.trace import Status, StatusCode

import common

log = logging.getLogger("tl.api")
DB_URL = os.getenv("TL_DB_URL", "http://db-service:8020")

common.setup_tracing()
common.setup_logging()
METRICS_API = common.setup_metrics()
if not common.TEST_MODE:
    common.start_metrics_server(METRICS_API["cpu"])

_http: httpx.AsyncClient | None = None


def get_http() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(base_url=DB_URL, timeout=10.0)
        HTTPXClientInstrumentor().instrument_client(_http)
    return _http


@asynccontextmanager
async def lifespan(app: FastAPI):
    _ = get_http()
    try:
        yield
    finally:
        global _http
        if _http is not None:
            await _http.aclose()
            _http = None


class FaultInjected(Exception):
    """Marker exception for the deterministic injected error fault."""


app = FastAPI(title="tracelink-api", lifespan=lifespan)


async def call_db(client: httpx.AsyncClient, q: str) -> httpx.Response:
    """Forward to db-service (module-level so tests can substitute it)."""
    return await client.get("/db/query", params={"q": q})


async def fetch_rows(q: str) -> dict:
    """Talk to db-service; normalize failures to RuntimeError."""
    try:
        upstream = await call_db(get_http(), q)
    except httpx.RequestError as exc:
        raise RuntimeError(f"db-service unreachable: {exc!r}") from exc
    if not upstream.is_success:
        raise RuntimeError(f"db-service returned {upstream.status_code}")
    body = upstream.json()
    return body if isinstance(body, dict) else {"rows": []}


@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": common.SERVICE_NAME}


@app.post("/api/charge")
async def charge(tier: str = "standard", q: str = "laptop"):
    route = "/api/charge"
    start = time.monotonic()
    trace_id = common.current_trace_id()
    log.info("charge.start", extra={"route": route, "tier": tier, "q": q})

    status = 500
    try:
        effects = common.fault_effects(common.SERVICE_NAME)
        if tier == "premium":
            await asyncio.sleep(0.150)  # deterministic synthetic work for premium tier
        if effects["latency_ms"]:
            await asyncio.sleep(min(effects["latency_ms"], 5000.0) / 1000.0)
        if effects["cpu_ms"]:
            await asyncio.to_thread(common.cpu_burn, min(effects["cpu_ms"], 2000.0))
        if common.should_fail(effects["fail_rate"]):
            raise FaultInjected(f"active faults: {effects['fault_ids']}")

        rows = await fetch_rows(q)
        status = 200
        log.info(
            "charge.complete",
            extra={
                "route": route,
                "status": status,
                "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
                "tier": tier,
            },
        )
        return JSONResponse(
            status_code=status,
            content={"charged": True, "total": len(rows.get("rows", [])), "trace_id": trace_id},
            headers={"X-Trace-Id": trace_id},
        )
    except FaultInjected as exc:
        status = 500
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, "injected_error_fault"))
        log.error(
            "charge.failed",
            extra={
                "route": route,
                "status": status,
                "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
                "error": "injected_error_fault",
            },
        )
        return JSONResponse(
            status_code=status,
            content={"error": "injected_error_fault", "trace_id": trace_id},
            headers={"X-Trace-Id": trace_id},
        )
    except RuntimeError as exc:
        status = 502
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, str(exc)[:120]))
        log.error(
            "charge.upstream_failed",
            extra={"route": route, "status": status, "error": repr(exc)},
        )
        return JSONResponse(
            status_code=status,
            content={"error": "upstream_failed", "trace_id": trace_id},
            headers={"X-Trace-Id": trace_id},
        )
    finally:
        common.record_request(METRICS_API, route, status, time.monotonic() - start)


FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz")

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("TL_PORT", "8010")),
        log_config=None,  # keep every line routed through our JSON logging
        access_log=False,
    )
