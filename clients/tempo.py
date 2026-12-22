"""Tempo HTTP API client (traces backend).

- ``search``: TraceQL search over a window, returns trace summaries.
- ``get_trace``: fetch + parse one trace into flat spans with service name,
  span-tree depth data (ids, parents), duration and error status.

NOTE: the trace JSON stores ids base64-encoded (16-byte trace ids, 8-byte
span ids) while TraceQL search results, logs, and OTel Python logs use hex —
ids are normalized to hex here so trace_id/span_id joins work across signals.
"""

from __future__ import annotations

import base64
import binascii

import httpx


def _parse_id(raw) -> str | None:
    """base64 16-byte trace id or 8-byte span id -> hex; pass hex through."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        decoded = base64.b64decode(raw, validate=True)
        if len(decoded) in (8, 16):
            return decoded.hex()
    except (binascii.Error, ValueError):
        pass
    return raw



class TempoClient:
    def __init__(self, base_url: str = "http://localhost:3200", client=None, timeout_s: float = 45.0):
        import httpx

        self.base_url = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=timeout_s)

    def _get_with_retry(self, url: str, params: dict | None = None, headers: dict | None = None):
        """GET with one retry: long-idle pooled connections to Tempo can be
        reaped server-side; drop the pool once and re-open before failing."""
        try:
            return self._http.get(url, params=params, headers=headers)
        except httpx.TransportError:
            self._http.close()  # drop the stale pool; next get() reopens
            return self._http.get(url, params=params, headers=headers)

    def search(self, q: str, start_ns: int | None = None, end_ns: int | None = None, limit: int = 20) -> list[dict]:
        # NOTE: Tempo's search API takes time bounds in unix *seconds* even
        # though the rest of its API is nanoseconds — convert here so callers
        # can pass ns consistently.
        params = {"q": q, "limit": int(limit)}
        if start_ns is not None:
            params["start"] = int(start_ns // 10 ** 9)
        if end_ns is not None:
            params["end"] = int(end_ns // 10 ** 9)
        resp = self._get_with_retry(f"{self.base_url}/api/search", params=params)
        if resp.status_code != 200:
            raise RuntimeError(f"tempo search http {resp.status_code}: {resp.text[:200]}")
        payload = resp.json()
        return list(payload.get("traces", []))

    def get_trace(self, trace_id: str):
        resp = self._get_with_retry(
            f"{self.base_url}/api/traces/{trace_id}",
            headers={"Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"tempo trace {trace_id} http {resp.status_code}: {resp.text[:200]}")
        return parse_trace_json(resp.json())


def parse_trace_json(trace: dict) -> dict:
    """Flatten Tempo's batched JSON (resource attrs + scopeSpans) per span."""
    spans = []
    for batch in trace.get("batches", []):
        resource = batch.get("resource", {})
        service = None
        for attr in resource.get("attributes", []):
            if attr.get("key") == "service.name":
                service = attr.get("value", {}).get("stringValue")
        for scope in batch.get("scopeSpans", []):
            for span in scope.get("spans", []):
                attrs = {a.get("key"): _attr_value(a.get("value", {})) for a in span.get("attributes", [])}
                status = span.get("status", {}) or {}
                message = status.get("message") or ""
                code = status.get("code")
                http_code = attrs.get("http.status_code")
                http_code = int(http_code) if http_code is not None and str(http_code).isdigit() else None
                start_ns = int(span.get("startTimeUnixNano", 0))
                end_ns = int(span.get("endTimeUnixNano", 0))
                error = bool(message) or code == 2 or (http_code is not None and http_code >= 500)
                kind = str(span.get("kind", "")).replace("SPAN_KIND_", "").lower()
                spans.append(
                    {
                        "trace_id": _parse_id(span.get("traceId")),
                        "span_id": _parse_id(span.get("spanId")),
                        "parent_id": _parse_id(span.get("parentSpanId")),
                        "service": service,
                        "name": span.get("name"),
                        "start_ns": start_ns,
                        "end_ns": end_ns,
                        "duration_ns": max(0, end_ns - start_ns),
                        "kind": kind,
                        "status_message": message,
                        "http_status": http_code,
                        "error": error,
                    }
                )
    trace_id = trace.get("traceID") or (
        spans[0].get("trace_id") if spans else None
    )
    return {"trace_id": trace_id, "spans": spans}


def _attr_value(value: dict):
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value:
            return value[key]
    return None
