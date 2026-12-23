"""TraceLink demo service: frontend (edge of the request path).

GET /checkout  ->  api:8010 /api/charge  ->  db-service:8020 /db/query
The response embeds the current trace_id (also exposed as X-Trace-Id) so a
request can be found in Loki/Tempo/Grafana by hand.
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

log = logging.getLogger("tl.frontend")
API_URL = os.getenv("TL_API_URL", "http://api:8010")

common.setup_tracing()
common.setup_logging()
METRICS_API = common.setup_metrics()
if not common.TEST_MODE:
    common.start_metrics_server(METRICS_API["cpu"])

_http: httpx.AsyncClient | None = None


def get_http() -> httpx.AsyncClient:
    """Shared outbound client; instrumented for W3C propagation."""
    global _http
    if _http is None:
        _http = httpx.AsyncClient(base_url=API_URL, timeout=10.0)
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


app = FastAPI(title="tracelink-frontend", lifespan=lifespan)


async def call_api(client: httpx.AsyncClient, tier: str, q: str) -> httpx.Response:
    """Forward to the api service (module-level so tests can substitute it)."""
    return await client.post("/api/charge", params={"tier": tier, "q": q})


class FaultInjected(Exception):
    """Marker exception for the deterministic injected error fault."""


@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": common.SERVICE_NAME}


@app.get("/checkout")
async def checkout(tier: str = "standard", q: str = "laptop"):
    route = "/checkout"
    start = time.monotonic()
    trace_id = common.current_trace_id()
    log.info("checkout.start", extra={"route": route, "tier": tier, "trace_id": trace_id})

    status = 500
    try:
        # self-faults (Phase 2 targets any service)
        effects = common.fault_effects(common.SERVICE_NAME)
        if effects["latency_ms"]:
            await asyncio.sleep(min(effects["latency_ms"], 5000.0) / 1000.0)
        if effects["cpu_ms"]:
            await asyncio.to_thread(common.cpu_burn, min(effects["cpu_ms"], 2000.0))
        if common.should_fail(effects["fail_rate"]):
            raise FaultInjected(f"active faults: {effects['fault_ids']}")

        upstream = await call_api(get_http(), tier, q)
        body = upstream.json()
        status = upstream.status_code
        if not upstream.is_success:
            log.error(
                "checkout.upstream_declined",
                extra={
                    "route": route,
                    "upstream_status": status,
                    "error": body.get("error", "unknown"),
                },
            )
        else:
            log.info(
                "checkout.complete",
                extra={
                    "route": route,
                    "status": status,
                    "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
                    "tier": tier,
                },
            )
        return JSONResponse(
            status_code=status,
            content={
                "order_id": f"ord-{trace_id[:8]}",
                "status": "ok" if upstream.is_success else "declined",
                "total": body.get("total", 0),
                "trace_id": trace_id,
            },
            headers={"X-Trace-Id": trace_id},
        )
    except FaultInjected as exc:
        status = 500
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, "injected_error_fault"))
        log.error(
            "checkout.failed",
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
    except httpx.RequestError as exc:
        log.error("checkout.upstream_unreachable", extra={"route": route, "error": repr(exc)})
        trace.get_current_span().record_exception(exc)
        status = 502
        return JSONResponse(
            status_code=status,
            content={"error": "upstream_unreachable", "trace_id": trace_id},
            headers={"X-Trace-Id": trace_id},
        )
    finally:
        common.record_request(METRICS_API, route, status, time.monotonic() - start)


FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz")

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("TL_PORT", "8000")),
        log_config=None,  # keep every line routed through our JSON logging
        access_log=False,
    )
