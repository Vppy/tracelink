"""TraceLink demo service: db-service (deepest tier, leaf of the call tree).

GET /db/query
Deterministic base latency TL_DB_BASE_MS (20 ms) to give traces realistic depth.
Fault hooks (Phase 2) can add latency, burn CPU or force 5xx on this service too.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.trace import Status, StatusCode

import common

log = logging.getLogger("tl.db")

common.setup_tracing()
common.setup_logging()
METRICS_API = common.setup_metrics()
if not common.TEST_MODE:
    common.start_metrics_server(METRICS_API["cpu"])


class FaultInjected(Exception):
    """Marker exception for the deterministic injected error fault."""


app = FastAPI(title="tracelink-db")


def db_wait_ms() -> float:
    """Base query latency; re-read from env so tests can trim it."""
    return max(0.0, float(os.getenv("TL_DB_BASE_MS", "20")))


@app.get("/healthz")
async def healthz():
    return {"ok": True, "service": common.SERVICE_NAME}


@app.get("/db/query")
async def query(q: str = "laptop"):
    route = "/db/query"
    start = time.monotonic()
    trace_id = common.current_trace_id()
    log.info("query.start", extra={"route": route, "q": q})

    status = 500
    try:
        effects = common.fault_effects(common.SERVICE_NAME)
        wait_ms = db_wait_ms() + effects["latency_ms"]
        if wait_ms:
            await asyncio.sleep(min(wait_ms, 7000.0) / 1000.0)
        if effects["cpu_ms"]:
            await asyncio.to_thread(common.cpu_burn, min(effects["cpu_ms"], 2000.0))
        if common.should_fail(effects["fail_rate"]):
            raise FaultInjected(f"active faults: {effects['fault_ids']}")

        rows = [{"pk": i, "item": f"{q}-part-{i}", "priceUsd": 10 + i} for i in range(3)]
        status = 200
        log.info(
            "query.complete",
            extra={
                "route": route,
                "status": status,
                "duration_ms": round((time.monotonic() - start) * 1000.0, 2),
                "rows": len(rows),
            },
        )
        return JSONResponse(
            status_code=status,
            content={"rows": rows, "trace_id": trace_id},
            headers={"X-Trace-Id": trace_id},
        )
    except FaultInjected as exc:
        status = 500
        span = trace.get_current_span()
        span.record_exception(exc)
        span.set_status(Status(StatusCode.ERROR, "injected_error_fault"))
        log.error(
            "query.failed",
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
    finally:
        common.record_request(METRICS_API, route, status, time.monotonic() - start)


FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz")

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=int(os.getenv("TL_PORT", "8020")),
        log_config=None,  # keep every line routed through our JSON logging
        access_log=False,
    )
