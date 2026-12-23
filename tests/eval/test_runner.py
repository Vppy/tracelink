"""Phase 5: deterministic evaluation logic (no live stack, fake clock)."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone

import pytest

from eval import run_eval, runner

UTC = timezone.utc


# ------------------------------------------------------------------ helpers


def make_report(ranking=("api", "frontend"), *, anchor="api", timeline=None, note=None):
    """Minimal engine-shaped report with the given root-cause order."""
    root_causes = [
        {
            "rank": index,
            "service": service,
            "score": round(1.0 / (index + 1), 4),
            "components": {
                "earliest_anomaly": 1.0,
                "deepest_failing_span": 0.0,
                "error_log_density": 0.0,
            },
            "evidence": [],
        }
        for index, service in enumerate(ranking, start=1)
    ]
    if not ranking:
        return {
            "incident": None,
            "timeline": timeline or [],
            "root_causes": [],
            "confidence": 0.0,
            "note": note or "no anomalies detected",
        }
    return {
        "incident": {
            "analysis_window": [800, 1100],
            "window": [900, 1200],
            "window_iso": ["2026-10-23T12:00:00.000Z", "2026-10-23T12:05:00.000Z"],
            "anchor_anomaly": {
                "service": anchor,
                "metric": "error_rate",
                "ts": 1000.0,
                "ts_iso": "2026-10-23T12:01:40.000Z",
                "value": 0.9,
                "formatted": "0.900/s",
                "z": 999.0,
            },
            "anomalies": [],
            "services": list(ranking),
            "max_span_depth": 1,
        },
        "timeline": timeline or [],
        "root_causes": root_causes,
        "confidence": 0.5,
    }


class FakeClock:
    def __init__(self, start: float = 1_792_760_000.0):
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        assert seconds > 0, "runner must never sleep for a non-positive duration"
        self.sleeps.append(seconds)
        self.t += seconds


def fake_inject(clock: FakeClock, calls: list):
    counter = {"n": 0}

    def inject(service: str, fault: str, duration_s: float) -> dict:
        counter["n"] += 1
        start = datetime.fromtimestamp(clock.t, tz=UTC)
        end = start + timedelta(seconds=duration_s)
        record = {
            "id": f"{service}-{fault}-{counter['n']}",
            "service": service,
            "type": fault,
            "start": start.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "end": end.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "params": {},
        }
        calls.append((clock.t, service, fault, duration_s, record))
        return record

    return inject


# ------------------------------------------------------------ pure comparisons


def test_scenarios_grid_and_only():
    grid = runner.scenarios()
    assert len(grid) == 9
    assert [s.name for s in grid[:3]] == ["frontend-cpu", "frontend-latency", "frontend-errors"]
    assert all(scn.service in runner.SERVICES and scn.fault in runner.FAULTS for scn in grid)

    only = runner.scenarios(only=["db-service-cpu", "api-errors"])
    assert [s.name for s in only] == ["api-errors", "db-service-cpu"]  # grid order preserved
    assert runner.scenarios(services=["api"], faults=["latency"]) == [runner.Scenario("api", "latency")]


def test_evaluate_report_top1_top3_and_baseline():
    # engine says api first; the earliest timeline events are a frontend log (t=100)
    # followed by an api log (t=101) -> timestamp-only baseline picks frontend.
    timeline = [
        {"ts": 100.0, "kind": "log", "service": "frontend", "text": "ERROR: upstream"},
        {"ts": 101.0, "kind": "log", "service": "api", "text": "ERROR: failed"},
    ]
    report = make_report(["api", "frontend"], timeline=timeline)

    hit = runner.evaluate_report(report, "api")
    assert hit["detected"] is True
    assert hit["ranking"] == ["api", "frontend"]
    assert hit["top1"] == "api" and hit["top2"] == "frontend" and hit["top3"] is None
    assert hit["top1_hit"] is True and hit["top3_hit"] is True
    assert hit["baseline_ranking"] == ["frontend", "api"]
    assert hit["baseline_top1"] == "frontend"
    assert hit["baseline_top1_hit"] is False and hit["baseline_top3_hit"] is True
    assert hit["anchor_service"] == "api"
    assert hit["anchor_metric"] == "error_rate"
    assert hit["anchor_ts"] == "2026-10-23T12:01:40.000Z"
    assert hit["confidence"] == 0.5

    # baseline wins when the true root cause is the earliest timestamp
    other = runner.evaluate_report(report, "frontend")
    assert other["top1_hit"] is False and other["top3_hit"] is True
    assert other["baseline_top1_hit"] is True and other["baseline_top3_hit"] is True


def test_baseline_ranking_uses_earliest_symptom_and_ignores_routine_events():
    timeline = [
        # routine pre-incident noise: must NOT count as symptoms
        {"ts": 50.0, "kind": "log", "service": "db-service", "text": "INFO: query.start"},
        {"ts": 60.0, "kind": "trace", "service": "frontend", "text": "span GET /checkout (25ms)"},
        {"ts": 70.0, "kind": "log", "service": "api", "text": "INFO: charge.complete"},
        # symptoms: failing span (db, 105), ERROR log (frontend, 100), metric (api, 100)
        {"ts": 105.0, "kind": "trace", "service": "db-service", "text": "span GET /db/query (20ms) ERROR (http=500)"},
        {"ts": 100.0, "kind": "log", "service": "frontend", "text": "ERROR: checkout.upstream_declined"},
        {"ts": 100.0, "kind": "metric", "service": "api", "text": "anomaly: error_rate=0.300/s (z=999.0)"},
        {"ts": 110.0, "kind": "log", "service": "api", "text": "ERROR: charge.failed"},
    ]
    # api and frontend tie at 100 -> alphabetical; db-service's first symptom is 105
    assert runner.baseline_ranking({"timeline": timeline}) == ["api", "frontend", "db-service"]

    tie = [
        {"ts": 100.0, "kind": "metric", "service": "frontend", "text": "anomaly"},
        {"ts": 100.0, "kind": "metric", "service": "api", "text": "anomaly"},
        {"ts": 100.0, "kind": "metric", "service": "db-service", "text": "anomaly"},
    ]
    assert runner.baseline_ranking({"timeline": tie}) == ["api", "db-service", "frontend"]

    # a timeline with only routine events has no baseline candidates
    routine_only = [
        {"ts": 1.0, "kind": "log", "service": "api", "text": "INFO: charge.start"},
        {"ts": 2.0, "kind": "trace", "service": "frontend", "text": "span GET /checkout (25ms)"},
    ]
    assert runner.baseline_ranking({"timeline": routine_only}) == []
    assert runner.baseline_ranking({}) == []


def test_evaluate_report_without_incident_is_a_miss():
    outcome = runner.evaluate_report(
        {"incident": None, "timeline": [], "root_causes": [], "note": "no anomalies"},
        "api",
    )
    assert outcome["detected"] is False
    assert outcome["ranking"] == [] and outcome["top1"] is None
    assert outcome["top1_hit"] is False and outcome["top3_hit"] is False
    assert outcome["baseline_top1_hit"] is False
    # None report is tolerated too
    assert runner.evaluate_report(None, "api")["detected"] is False


# ------------------------------------------------------------ scenario runner


def test_run_scenarios_measures_ttd_and_cycle_isolation():
    clock = FakeClock()
    inject_calls: list = []
    reports = iter(
        [
            # scenario 1 (api errors): poll 1 wrong top-1 but top-3 hit, poll 2 correct
            make_report(["frontend", "api"], timeline=[{"ts": 100.0, "kind": "metric", "service": "api", "text": "anomaly: x"}]),
            make_report(["api", "frontend"], timeline=[{"ts": 100.0, "kind": "metric", "service": "api", "text": "anomaly: x"}]),
            # scenario 2 (api cpu): never top-1, top-3 hit from the first poll;
            # baseline ranks by earliest symptom (frontend first) but still places api in its top 3
            make_report(
                ["frontend", "db-service", "api"],
                timeline=[
                    {"ts": 100.0, "kind": "metric", "service": "frontend", "text": "anomaly: f"},
                    {"ts": 101.0, "kind": "metric", "service": "api", "text": "anomaly: a"},
                    {"ts": 102.0, "kind": "metric", "service": "db-service", "text": "anomaly: d"},
                ],
            ),
            make_report(
                ["frontend", "db-service", "api"],
                timeline=[
                    {"ts": 100.0, "kind": "metric", "service": "frontend", "text": "anomaly: f"},
                    {"ts": 101.0, "kind": "metric", "service": "api", "text": "anomaly: a"},
                    {"ts": 102.0, "kind": "metric", "service": "db-service", "text": "anomaly: d"},
                ],
            ),
        ]
    )
    queried_windows: list[int] = []

    def query_fn(window_s: int) -> dict:
        queried_windows.append(window_s)
        return next(reports)

    logs: list[str] = []
    rows = runner.run_scenarios(
        [runner.Scenario("api", "errors"), runner.Scenario("api", "cpu")],
        inject_fn=fake_inject(clock, inject_calls),
        query_fn=query_fn,
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        duration_s=40.0,
        window_s=180,
        polls=[25.0, 50.0],
        cycle_s=195.0,
        log=logs.append,
    )

    assert len(rows) == 2
    assert queried_windows == [180, 180, 180, 180]

    # timing: faults injected 195s apart (second fault at start1 + 195)
    assert len(inject_calls) == 2
    t0, svc0, fault0, dur0, rec0 = inject_calls[0]
    t1, svc1, fault1, dur1, rec1 = inject_calls[1]
    assert (svc0, fault0, dur0) == ("api", "errors", 40.0)
    assert (svc1, fault1, dur1) == ("api", "cpu", 40.0)
    assert t1 - t0 == pytest.approx(195.0)
    # waits: 25 (poll1), 25 (poll2), 145 (cycle gap), 25, 25
    assert clock.sleeps == pytest.approx([25.0, 25.0, 145.0, 25.0, 25.0])

    row1, row2 = rows
    assert row1["scenario"] == "api-errors" and row2["scenario"] == "api-cpu"
    assert row1["service"] == "api" and row1["fault"] == "errors"
    assert row1["fault_id"] == rec0["id"] and row1["fault_start"] == rec0["start"]
    assert row1["fault_end"] == rec0["end"]

    # scenario 1: final report is the poll-2 report (top-1 hit), TTD top-1 = 50s, top-3 = 25s
    assert row1["detected"] is True
    assert row1["top1"] == "api" and row1["top2"] == "frontend" and row1["top3"] == ""
    assert row1["top1_hit"] is True and row1["top3_hit"] is True
    assert row1["ranking"] == "api;frontend"
    assert row1["time_to_diagnosis_s"] == 50.0
    assert row1["top3_time_to_diagnosis_s"] == 25.0
    assert row1["baseline_top1"] == "api" and row1["baseline_top1_hit"] is True
    assert row1["baseline_top3_hit"] is True
    assert row1["anchor_service"] == "api" and row1["anchor_ts"] == "2026-10-23T12:01:40.000Z"
    polls1 = json.loads(row1["polls"])
    assert [p["scheduled_s"] for p in polls1] == [25.0, 50.0]
    assert [p["observed_s"] for p in polls1] == [25.0, 50.0]
    assert [p["top1_hit"] for p in polls1] == [False, True]
    assert polls1[0]["ranking"] == ["frontend", "api"]

    # scenario 2: never top-1; top-3 at first poll; baseline disagrees (earliest = frontend)
    assert row2["top1"] == "frontend" and row2["top3"] == "api"
    assert row2["top1_hit"] is False and row2["top3_hit"] is True
    assert row2["ranking"] == "frontend;db-service;api"
    assert row2["time_to_diagnosis_s"] == ""
    assert row2["top3_time_to_diagnosis_s"] == 25.0
    assert row2["baseline_top1"] == "frontend" and row2["baseline_top1_hit"] is False
    assert row2["baseline_top3_hit"] is True

    assert any("[1/2] api-errors" in line for line in logs)
    assert any("[2/2] api-cpu" in line for line in logs)


def test_run_scenarios_handles_no_incident_reports():
    clock = FakeClock()
    rows = runner.run_scenarios(
        [runner.Scenario("frontend", "latency")],
        inject_fn=fake_inject(clock, []),
        query_fn=lambda window_s: make_report([], note="no anomalies detected"),
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        duration_s=40.0,
        window_s=180,
        polls=[10.0],
    )
    row = rows[0]
    assert row["detected"] is False
    assert row["top1"] == "" and row["top2"] == "" and row["top3"] == ""
    assert row["top1_hit"] is False and row["top3_hit"] is False
    assert row["time_to_diagnosis_s"] == "" and row["top3_time_to_diagnosis_s"] == ""
    assert row["baseline_top1"] == "" and row["baseline_top1_hit"] is False
    assert row["anchor_service"] == "" and row["anchor_ts"] == ""
    assert row["confidence"] == 0.0


def test_run_scenarios_rejects_bad_polls():
    clock = FakeClock()
    for bad in ([], [25.0, 10.0], [0.0], [-5.0]):
        with pytest.raises(ValueError):
            runner.run_scenarios(
                [runner.Scenario("api", "cpu")],
                inject_fn=fake_inject(clock, []),
                query_fn=lambda window_s: make_report(),
                sleep_fn=clock.sleep,
                now_fn=clock.now,
                duration_s=40.0,
                window_s=180,
                polls=bad,
            )


def test_single_scenario_needs_no_cycle_wait():
    clock = FakeClock()
    rows = runner.run_scenarios(
        [runner.Scenario("api", "cpu")],
        inject_fn=fake_inject(clock, []),
        query_fn=lambda window_s: make_report(["api", "frontend"]),
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        duration_s=40.0,
        window_s=180,
        polls=[15.0, 30.0],
        cycle_s=195.0,
    )
    assert len(rows) == 1
    # no trailing cycle sleep after the last (only) scenario
    assert clock.sleeps == pytest.approx([15.0, 15.0])


# ------------------------------------------------------------- CSV / summary


def test_write_csv_columns_and_bool_formatting(tmp_path):
    clock = FakeClock()
    calls: list = []
    rows = runner.run_scenarios(
        [runner.Scenario("api", "errors"), runner.Scenario("db-service", "cpu")],
        inject_fn=fake_inject(clock, calls),
        query_fn=lambda window_s: make_report(["api", "frontend"], timeline=[]),
        sleep_fn=clock.sleep,
        now_fn=clock.now,
        duration_s=40.0,
        window_s=180,
        polls=[25.0, 50.0],
        cycle_s=195.0,
    )
    out = tmp_path / "nested" / "eval.csv"
    written = runner.write_csv(rows, out)
    assert written == out and out.exists()

    with open(out, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == runner.CSV_COLUMNS
        parsed = list(reader)
    assert len(parsed) == 2
    first, second = parsed
    assert first["scenario"] == "api-errors"
    assert first["detected"] == "true" and first["top1_hit"] == "true" and first["top3_hit"] == "true"
    assert first["time_to_diagnosis_s"] == "25.0"
    assert first["top3_time_to_diagnosis_s"] == "25.0"
    assert first["baseline_top1_hit"] == "false"
    assert json.loads(first["polls"])[0]["scheduled_s"] == 25.0
    # db-service cpu scenario: true service not in the report ranking -> miss + empty TTD
    assert second["scenario"] == "db-service-cpu"
    assert second["top1"] == "api" and second["top1_hit"] == "false" and second["top3_hit"] == "false"
    assert second["time_to_diagnosis_s"] == "" and second["top3_time_to_diagnosis_s"] == ""


def test_summarize_accuracy_ttd_and_baseline():
    rows = [
        {
            "scenario": "api-errors", "service": "api", "fault": "errors",
            "top1_hit": True, "top3_hit": True, "baseline_top1_hit": False, "baseline_top3_hit": True,
            "time_to_diagnosis_s": 50.0, "top3_time_to_diagnosis_s": 50.0,
        },
        {
            "scenario": "frontend-errors", "service": "frontend", "fault": "errors",
            "top1_hit": True, "top3_hit": True, "baseline_top1_hit": True, "baseline_top3_hit": True,
            "time_to_diagnosis_s": 25.0, "top3_time_to_diagnosis_s": 25.0,
        },
        {
            "scenario": "db-service-latency", "service": "db-service", "fault": "latency",
            "top1_hit": False, "top3_hit": True, "baseline_top1_hit": False, "baseline_top3_hit": True,
            "time_to_diagnosis_s": "", "top3_time_to_diagnosis_s": 25.0,
        },
        {
            "scenario": "api-latency", "service": "api", "fault": "latency",
            "top1_hit": True, "top3_hit": True, "baseline_top1_hit": True, "baseline_top3_hit": False,
            "time_to_diagnosis_s": 25.0, "top3_time_to_diagnosis_s": 25.0,
        },
    ]
    summary = runner.summarize(rows)
    assert summary["n"] == 4
    assert summary["top1_hits"] == 3 and summary["top1_accuracy"] == 0.75
    assert summary["top3_hits"] == 4 and summary["top3_accuracy"] == 1.0
    assert summary["baseline_top1_hits"] == 2 and summary["baseline_top1_accuracy"] == 0.5
    assert summary["baseline_top3_hits"] == 3 and summary["baseline_top3_accuracy"] == 0.75

    ttd = summary["time_to_diagnosis_s"]
    assert ttd["n"] == 3  # only top-1 hits have a top-1 diagnosis time
    assert ttd["median_s"] == 25.0
    assert ttd["mean_s"] == pytest.approx(33.33, abs=0.01)
    assert ttd["min_s"] == 25.0 and ttd["max_s"] == 50.0
    ttd3 = summary["top3_time_to_diagnosis_s"]
    assert ttd3["n"] == 4 and ttd3["max_s"] == 50.0

    assert summary["by_fault"]["errors"]["n"] == 2
    assert summary["by_fault"]["errors"]["top1_accuracy"] == 1.0
    assert summary["by_fault"]["latency"]["n"] == 2
    assert summary["by_fault"]["latency"]["top1_accuracy"] == 0.5
    assert summary["by_service"]["api"]["n"] == 2 and summary["by_service"]["api"]["top1_accuracy"] == 1.0
    assert summary["by_service"]["db-service"]["top1_accuracy"] == 0.0
    assert summary["by_service"]["db-service"]["top3_accuracy"] == 1.0

    text = runner.format_summary(summary)
    assert "4 scenario(s)" in text
    assert "top-1 accuracy: 3/4 (75.0%)" in text
    assert "baseline: top-1 2/4 (50.0%)" in text
    assert "time-to-diagnosis (top-1): n=3, median=25.0s, mean=33.33s" in text
    assert "errors" in text and "db-service" in text


def test_summarize_empty_rows_has_no_division_errors():
    summary = runner.summarize([])
    assert summary["n"] == 0
    assert summary["top1_accuracy"] == 0.0 and summary["top3_accuracy"] == 0.0
    assert summary["time_to_diagnosis_s"] == {
        "n": 0, "mean_s": None, "median_s": None, "min_s": None, "max_s": None
    }
    assert "0 scenario(s)" in runner.format_summary(summary)


# ------------------------------------------------------------- run_eval CLI


def _parse_args(argv):
    parser = run_eval.build_parser()
    args = parser.parse_args(argv)
    scn = runner.scenarios(
        services=run_eval._csv_list(args.services),
        faults=run_eval._csv_list(args.faults),
        only=run_eval._csv_list(args.only) or None,
    )
    return parser, args, scn


def test_cli_timing_validation():
    # defaults are valid
    parser, args, scn = _parse_args(["--only", "api-errors"])
    assert len(scn) == 1
    assert run_eval.validate_args(args, scn, parser) == [10.0, 20.0]

    # multi-scenario default cycle (235) satisfies the derived minimum
    # (window 150 - min poll 10 + duration 22 + 70 = 232)
    parser, args, scn = _parse_args(["--only", "api-errors,api-cpu"])
    assert len(scn) == 2
    assert run_eval.validate_args(args, scn, parser) == [10.0, 20.0]

    def rejects(argv):
        parser, args, scn = _parse_args(argv)
        with pytest.raises(SystemExit) as exc:
            run_eval.validate_args(args, scn, parser)
        assert exc.value.code == 2

    rejects(["--only", "api-errors", "--window", "100"])  # not enough baseline at last poll
    rejects(["--only", "api-errors", "--polls", "20,10"])  # descending
    rejects(["--only", "api-errors", "--polls", ""])  # no polls
    rejects(["--only", "api-errors", "--duration", "0"])
    rejects(["--only", "api-errors", "--duration", "15"])  # ends before the last poll (20s)
    rejects(["--only", "api-errors,api-cpu", "--cycle", "230"])  # previous rate window still decaying in window
    rejects(
        ["--only", "api-errors,api-cpu", "--polls", "60,210", "--window", "330", "--duration", "220", "--cycle", "400"]
    )  # min cycle = 330-60+220+70 = 560

    # boundary: exact minima are accepted
    parser, args, scn = _parse_args(
        ["--only", "api-errors,api-cpu", "--polls", "10,20", "--window", "140", "--duration", "20", "--cycle", "220"]
    )
    assert run_eval.validate_args(args, scn, parser) == [10.0, 20.0]


class _FakeResponse:
    def __init__(self, payload: dict):
        self._body = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        return self._body.read()


def test_query_engine_posts_window(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        captured["method"] = request.get_method()
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse({"incident": None, "timeline": [], "root_causes": []})

    monkeypatch.setattr(run_eval.urllib.request, "urlopen", fake_urlopen)
    report = run_eval.query_engine("http://engine.test:18600/", 180, timeout=42.0)
    assert report == {"incident": None, "timeline": [], "root_causes": []}
    assert captured["url"] == "http://engine.test:18600/incident"
    assert captured["method"] == "POST"
    assert captured["body"] == {"analysis_window_s": 180}
    assert captured["timeout"] == 42.0
    assert captured["headers"]["Content-type"] == "application/json"


def test_check_engine_hits_healthz(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout=None):
        captured["url"] = request.full_url
        return _FakeResponse({"status": "ok", "time": 1.0})

    monkeypatch.setattr(run_eval.urllib.request, "urlopen", fake_urlopen)
    assert run_eval.check_engine("http://engine.test:18600/") == {"status": "ok", "time": 1.0}
    assert captured["url"] == "http://engine.test:18600/healthz"
