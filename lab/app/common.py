"""Shared plumbing for TraceLink demo services (Phase 1).

Responsibilities:
- OpenTelemetry tracing: spans -> OTLP gRPC -> otel-collector -> Tempo.
  Context propagation across services is W3C traceparent via HTTP instrumentation.
- Structured JSON logging: ONE compact JSON object per line. Every line contains
  ts, level, service, msg, trace_id, span_id (+ contextual extras). Lines go to
  stdout and, via OTLP, to Loki (native OTLP) so the Loki log body is the same
  JSON line the service printed.
- Prometheus metrics (pull model): tracelink_requests_total,
  tracelink_request_latency_seconds, tracelink_process_cpu_percent on :9091.
- Fault hooks for Phase 2: reads TL_FAULT_FILE (a JSON list) if the file exists;
  no-op otherwise. Fault entries: {"service","type","start","end",
  "params":{...}} with ISO-8601 timestamps.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timezone

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggingHandler, LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

RESERVED_ATTRS = {
    "args", "asctime", "created", "exc_info", "exc_text", "filename", "funcName",
    "levelname", "levelno", "lineno", "module", "msecs", "message", "msg", "name",
    "pathname", "process", "processName", "relativeCreated", "stack_info",
    "thread", "threadName", "taskName",
}

# W3C "no active trace" representation, so the field is always present.
TRACE_ID_NONE = "0" * 32
SPAN_ID_NONE = "0" * 16

SERVICE_NAME = os.getenv("SERVICE_NAME", "unknown")
OTLP_ENDPOINT = os.getenv("TL_OTLP_ENDPOINT", "otel-collector:4317")
METRICS_PORT = int(os.getenv("TL_METRICS_PORT", "9091"))
TEST_MODE = os.getenv("TL_TEST", "") == "1"

_tracer_provider: TracerProvider | None = None
_logger_provider: LoggerProvider | None = None
_test_span_exporter = None
_metrics_api: dict | None = None
_fail_counter = itertools.count()


# --------------------------------------------------------------------------- #
# time / ids
# --------------------------------------------------------------------------- #

def now_iso() -> str:
    """ISO-8601 UTC with millisecond precision, e.g. 2026-10-23T12:34:56.789Z."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def current_trace_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else TRACE_ID_NONE


def current_span_id() -> str:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.span_id, "016x") if ctx.is_valid else SPAN_ID_NONE


# --------------------------------------------------------------------------- #
# logging
# --------------------------------------------------------------------------- #

class JsonFormatter(logging.Formatter):
    """One compact JSON object per line; the *same* string is shipped to Loki."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": SERVICE_NAME,
            "msg": record.getMessage(),
            "trace_id": current_trace_id(),
            "span_id": current_span_id(),
        }
        for key, value in vars(record).items():
            if key not in RESERVED_ATTRS and not key.startswith("_"):
                payload[key] = value
        if record.exc_info:
            payload["error"] = repr(record.exc_info[1])
        return json.dumps(payload, separators=(",", ":"), default=str)


class OTLPJsonHandler(LoggingHandler):
    """OTLP log handler whose body is the same compact JSON line we print.

    Python's LoggingHandler takes the body from the record message, so we
    rewrite record.msg to the JSON line before letting the base class emit.
    The stdout handler (added before this one) formats independently and is
    therefore unaffected by the rewrite.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            record.msg = JsonFormatter().format(record)
            record.args = None
            super().emit(record)
        except Exception:  # pragma: no cover - logging must never raise
            self.handleError(record)


def setup_logging() -> LoggerProvider | None:
    """Wire all loggers to JSON lines on stdout + OTLP -> Loki. Returns provider."""
    global _logger_provider
    root = logging.getLogger()
    for handler in root.handlers:
        if isinstance(handler, logging.StreamHandler) and isinstance(
            handler.formatter, JsonFormatter
        ):
            # Already wired (test processes import several service modules):
            # do not detach handlers that tests may have attached afterwards.
            return _logger_provider
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)
    stdout_handler = logging.StreamHandler(sys.stdout)
    stdout_handler.setFormatter(JsonFormatter())
    root.addHandler(stdout_handler)

    if TEST_MODE:
        return None

    provider = LoggerProvider(
        resource=Resource.create(
            {
                "service.name": SERVICE_NAME,
                "service.namespace": "tracelink",
                "deployment.environment": "lab",
            }
        )
    )
    provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=OTLP_ENDPOINT, insecure=True))
    )
    from opentelemetry._logs import set_logger_provider

    set_logger_provider(provider)
    root.addHandler(OTLPJsonHandler(level=logging.INFO, logger_provider=provider))

    # uvicorn sets handlers on its loggers at startup; route them through root so
    # *every* line is structured JSON.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True
    return provider


# --------------------------------------------------------------------------- #
# tracing
# --------------------------------------------------------------------------- #

def setup_tracing() -> TracerProvider:
    """Install (once) the global TracerProvider -> OTLP gRPC -> collector."""
    global _tracer_provider, _test_span_exporter
    if _tracer_provider is not None:
        return _tracer_provider

    resource = Resource.create(
        {
            "service.name": SERVICE_NAME,
            "service.namespace": "tracelink",
            "deployment.environment": "lab",
        }
    )
    _tracer_provider = TracerProvider(resource=resource)
    if TEST_MODE:
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        _test_span_exporter = InMemorySpanExporter()
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor

        _tracer_provider.add_span_processor(SimpleSpanProcessor(_test_span_exporter))
    else:
        _tracer_provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=OTLP_ENDPOINT, insecure=True)
            )
        )
    trace.set_tracer_provider(_tracer_provider)
    return _tracer_provider


# --------------------------------------------------------------------------- #
# metrics (Prometheus pull)
# --------------------------------------------------------------------------- #

def setup_metrics() -> dict:
    """Create the tracelink_* metrics (cached: one process == one registry)."""
    global _metrics_api
    if _metrics_api is not None:
        return _metrics_api
    from prometheus_client import Counter, Gauge, Histogram

    api = {
        "requests": Counter(
            "tracelink_requests",
            "Requests handled (label status = HTTP status)",
            ("service", "route", "status"),
        ),
        "latency": Histogram(
            "tracelink_request_latency_seconds",
            "End-to-end handler latency in seconds",
            ("service",),
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
        ),
        "cpu": Gauge(
            "tracelink_process_cpu_percent",
            "Process CPU usage percent (psutil)",
            ("service",),
        ),
    }
    _metrics_api = api
    return api


def _cpu_sampler_loop(gauge, interval: float = 2.0) -> None:  # pragma: no cover
    import psutil

    proc = psutil.Process()
    proc.cpu_percent(interval=None)  # prime baseline
    while True:
        time.sleep(interval)
        try:
            gauge.labels(SERVICE_NAME).set(proc.cpu_percent(interval=None))
        except Exception:
            pass


def start_metrics_server(cpu_gauge) -> None:  # pragma: no cover
    from prometheus_client import start_http_server

    start_http_server(METRICS_PORT)
    threading.Thread(target=_cpu_sampler_loop, args=(cpu_gauge,), daemon=True).start()


def record_request(api: dict, route: str, status: int, seconds: float) -> None:
    api["requests"].labels(SERVICE_NAME, route, str(status)).inc()
    api["latency"].labels(SERVICE_NAME).observe(seconds)


# --------------------------------------------------------------------------- #
# fault hooks (Phase 2 will write TL_FAULT_FILE; no-op when absent)
# --------------------------------------------------------------------------- #

def _parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def read_faults(path: str | None = None) -> list[dict]:
    path = path or os.getenv("TL_FAULT_FILE", "")
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def active_faults(service: str, path: str | None = None, now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    out = []
    for fault in read_faults(path):
        if fault.get("service") != service:
            continue
        start = _parse_iso(fault.get("start", ""))
        end = _parse_iso(fault.get("end", ""))
        if start and end and start <= now < end:
            out.append(fault)
    return out


def fault_effects(service: str, path: str | None = None, now: datetime | None = None) -> dict:
    """Collapse active faults into deterministic per-request effects."""
    effects = {"latency_ms": 0.0, "fail_rate": 0.0, "cpu_ms": 0.0, "fault_ids": []}
    for fault in active_faults(service, path, now):
        params = fault.get("params") or {}
        ftype = fault.get("type")
        fault_id = fault.get("id", f"{ftype}:{fault.get('start','')}")
        if ftype == "latency":
            effects["latency_ms"] += float(params.get("extra_ms", 300.0))
            effects["fault_ids"].append(fault_id)
        elif ftype == "errors":
            effects["fail_rate"] = max(effects["fail_rate"], float(params.get("fail_rate", 1.0)))
            effects["fault_ids"].append(fault_id)
        elif ftype == "cpu":
            effects["cpu_ms"] += float(params.get("cpu_ms", 400.0))
            effects["fault_ids"].append(fault_id)
    return effects


def cpu_burn(duration_ms: float) -> None:
    """Keep one core busy for duration_ms (so the CPU gauge moves)."""
    deadline = time.monotonic() + duration_ms / 1000.0
    value = 0
    while time.monotonic() < deadline:
        value = (value * 1103515245 + 12345) % 2147483648
    return None


def should_fail(fail_rate: float) -> bool:
    if fail_rate <= 0:
        return False
    if fail_rate >= 1.0:
        return True
    return next(_fail_counter) % max(1, round(1.0 / fail_rate)) == 0
