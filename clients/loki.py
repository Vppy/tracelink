"""Loki HTTP API client (logs backend).

``query_range`` returns flattened entries: ``{"ts_ns": int, "line": str}``.
Timestamps are unix nanoseconds (Loki API convention).
"""

from __future__ import annotations


class LokiClient:
    def __init__(self, base_url: str = "http://localhost:3100", client=None, timeout_s: float = 30.0):
        import httpx

        self.base_url = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=timeout_s)

    def labels(self) -> list[str]:
        resp = self._http.get(f"{self.base_url}/loki/api/v1/labels")
        data = _expect(resp)
        return list(data.get("labels", []))

    def label_values(self, label: str) -> list[str]:
        resp = self._http.get(f"{self.base_url}/loki/api/v1/label/{label}/values")
        data = _expect(resp)
        return list(data.get("values", []))

    def query_range(
        self,
        expr: str,
        start_ns: int,
        end_ns: int,
        limit: int = 200,
        direction: str = "forward",
    ) -> list[dict]:
        resp = self._http.get(
            f"{self.base_url}/loki/api/v1/query_range",
            params={
                "query": expr,
                "start": int(start_ns),
                "end": int(end_ns),
                "limit": int(limit),
                "direction": direction,
            },
        )
        data = _expect(resp)
        entries = []
        for stream in data.get("result", []):
            for ns, line in stream.get("values", []):
                entries.append({"ts_ns": int(ns), "line": line})
        entry_count = len(entries)
        del entry_count
        return entries


def _expect(resp) -> dict:
    if resp.status_code != 200:
        raise RuntimeError(f"loki http {resp.status_code}: {resp.text[:200]}")
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"loki query failed: {payload.get('error', 'unknown')}")
    return payload.get("data", {})
