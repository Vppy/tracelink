"""Prometheus HTTP API client (pull backend).

Instant and range queries. Range returns series as ``{"metric": labels,
"values": [(epoch_s, value), ...]}``.
"""

from __future__ import annotations


class PrometheusClient:
    def __init__(self, base_url: str = "http://localhost:19090", client=None, timeout_s: float = 30.0):
        import httpx

        self.base_url = base_url.rstrip("/")
        self._http = client or httpx.Client(timeout=timeout_s)

    def query_range(self, expr: str, start_s: int, end_s: int, step_s: int = 15) -> list[dict]:
        resp = self._http.get(
            f"{self.base_url}/api/v1/query_range",
            params={
                "query": expr,
                "start": int(start_s),
                "end": int(end_s),
                "step": int(step_s),
            },
        )
        data = _expect_matrix(resp)
        series = []
        for item in data["result"]:
            values = []
            for ts, value in item.get("values", []):
                import math

                try:
                    v = float(value)
                except (TypeError, ValueError):
                    continue
                if math.isnan(v):  # NaN samples are unusable
                    continue
                values.append((float(ts), v))
            series.append({"metric": dict(item.get("metric", {})), "values": values})
        return series

    def query(self, expr: str):
        """Instant query -> scalar value or None (missing series)."""
        resp = self._http.get(f"{self.base_url}/api/v1/query", params={"query": expr})
        data = _expect_matrix(resp)
        result = data["result"]
        if not result:
            return None
        return float(result[0]["value"][1])


def _expect_matrix(resp) -> dict:
    if resp.status_code != 200:
        raise RuntimeError(f"prometheus http {resp.status_code}: {resp.text[:200]}")
    payload = resp.json()
    if payload.get("status") != "success":
        raise RuntimeError(f"prometheus query failed: {payload.get('error', 'unknown')}")
    return payload.get("data", {})
