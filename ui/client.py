"""HTTP client used by the Streamlit UI to query the correlation engine."""

from __future__ import annotations

import os

import httpx

DEFAULT_ENGINE_URL = os.environ.get("TL_ENGINE_URL", "http://localhost:18600")


def incident_payload(analysis_window_s: int = 900, analysis_end_s: int | None = None) -> dict:
    """Request body for ``POST /incident``."""
    payload: dict = {"analysis_window_s": int(analysis_window_s)}
    if analysis_end_s is not None:
        payload["analysis_end_s"] = int(analysis_end_s)
    return payload


def fetch_incident(
    engine_url: str = DEFAULT_ENGINE_URL,
    analysis_window_s: int = 900,
    analysis_end_s: int | None = None,
    timeout: float = 180.0,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """POST /incident and return the decoded JSON report.

    ``transport`` exists so tests can replay recorded HTTP bodies without a
    live engine (httpx.MockTransport).
    """
    url = engine_url.rstrip("/") + "/incident"
    with httpx.Client(timeout=timeout, transport=transport) as http:
        response = http.post(url, json=incident_payload(analysis_window_s, analysis_end_s))
        response.raise_for_status()
        return response.json()
