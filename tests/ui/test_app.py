"""Phase 4: Streamlit app smoke test via streamlit.testing.v1.AppTest.

The engine call is stubbed (monkeypatched on ``ui.client``), so no live stack
or FastAPI server is needed.
"""

from pathlib import Path

from streamlit.testing.v1 import AppTest

import ui.client as client
from tests.ui.report_samples import sample_report

APP_PATH = str(Path(__file__).resolve().parents[2] / "ui" / "app.py")


def test_app_starts_without_a_report():
    at = AppTest.from_file(APP_PATH, default_timeout=20).run()
    assert not at.exception
    assert any("Run analysis" in info.value for info in at.info)


def test_app_fetches_and_renders_report(monkeypatch):
    calls = []

    def fake_fetch(engine_url, analysis_window_s=900, analysis_end_s=None, **kwargs):
        calls.append((engine_url, analysis_window_s))
        return sample_report()

    monkeypatch.setattr(client, "fetch_incident", fake_fetch)

    at = AppTest.from_file(APP_PATH, default_timeout=20).run()
    assert not at.exception

    at.sidebar.text_input(key="engine_url").set_value("http://engine.test:18600")
    at.sidebar.number_input(key="analysis_window_s").set_value(600)
    at.button(key="run_analysis").click().run()
    assert not at.exception
    assert calls == [("http://engine.test:18600", 600)]

    # summary cards
    assert at.metric[0].label == "Likely root cause"
    assert at.metric[0].value == "api"
    assert at.metric[1].value == "60.7%"

    # ranked root causes table + timeline table
    root_df = at.dataframe[0].value
    assert list(root_df["service"]) == ["api", "frontend"]
    assert list(root_df["rank"]) == [1, 2]
    timeline_df = at.dataframe[1].value
    assert len(timeline_df) == 4
    assert list(timeline_df.columns) == ["ts", "kind", "service", "link", "trace_id", "event"]

    # filters are client-side over the cached report (no extra engine call)
    at.multiselect(key="f_kind").set_value(["log"]).run()
    assert not at.exception
    assert len(at.dataframe[1].value) == 2
    at.text_input(key="f_trace_id").set_value("ABC").run()
    assert len(at.dataframe[1].value) == 1
    at.text_input(key="f_trace_id").set_value("does-not-exist").run()
    assert any("No events match" in info.value for info in at.info)
    assert len(calls) == 1


def test_app_shows_engine_errors(monkeypatch):
    def failing_fetch(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(client, "fetch_incident", failing_fetch)

    at = AppTest.from_file(APP_PATH, default_timeout=20).run()
    at.button(key="run_analysis").click().run()
    assert not at.exception
    assert at.error and "connection refused" in at.error[0].value


def test_app_handles_no_anomalies(monkeypatch):
    monkeypatch.setattr(
        client,
        "fetch_incident",
        lambda *a, **k: {
            "incident": None,
            "timeline": [],
            "root_causes": [],
            "confidence": 0.0,
            "note": "no anomalies detected in analysis window 1..901",
        },
    )
    at = AppTest.from_file(APP_PATH, default_timeout=20).run()
    at.button(key="run_analysis").click().run()
    assert not at.exception
    assert any("No incident detected" in w.value for w in at.warning)
