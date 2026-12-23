"""Phase 4: httpx client between the UI and the engine."""

import json

import httpx
import pytest

from ui import client


def test_incident_payload():
    assert client.incident_payload() == {"analysis_window_s": 900}
    assert client.incident_payload(600, 1792761352) == {
        "analysis_window_s": 600,
        "analysis_end_s": 1792761352,
    }


def test_fetch_incident_posts_to_engine():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"incident": None, "timeline": [], "root_causes": []})

    report = client.fetch_incident(
        "http://engine.test:18600/", analysis_window_s=600, transport=httpx.MockTransport(handler)
    )
    assert report == {"incident": None, "timeline": [], "root_causes": []}
    assert seen == {
        "method": "POST",
        "url": "http://engine.test:18600/incident",
        "body": {"analysis_window_s": 600},
    }


def test_fetch_incident_raises_on_http_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "backends down"})

    with pytest.raises(httpx.HTTPStatusError):
        client.fetch_incident(
            "http://engine.test:18600",
            analysis_window_s=600,
            transport=httpx.MockTransport(handler),
        )
