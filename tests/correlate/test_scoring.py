"""Unit tests for the rule-based root-cause scoring."""

import pytest

from correlate import engine

CFG = {
    "analysis": {"step_s": 15, "window_points": 12, "min_points": 8, "z_threshold": 3.0, "cooldown_s": 60},
    "incident": {"before_s": 300, "after_s": 120},
    "pull": {},
    "weights": {"earliest_anomaly": 0.4, "deepest_failing_span": 0.3, "error_log_density": 0.3},
}


def _anom(service, ts, metric="error_rate"):
    return {"service": service, "metric": metric, "ts": ts, "value": 1.0, "z": 9.0}


def _fail(service, span_id, depth, name="POST /api/charge"):
    return (
        {
            "service": service,
            "span_id": span_id,
            "name": name,
            "kind": "server",
            "status_message": "fault injected",
        },
        depth,
    )


def _log(service):
    return {"service": service}


def test_earliest_and_deepest_service_wins():
    anomalies = [_anom("api", 100.0), _anom("frontend", 100.0)]
    # backend failing span sits one level below the frontend root span
    failing = [_fail("api", "s1", 1), _fail("frontend", "s0", 0)]
    logs = [_log("api")] * 6 + [_log("frontend")] * 4

    candidates, confidence = engine._score_root_causes(
        anomalies, failing, logs, CFG, (0.0, 600.0)
    )
    assert candidates[0]["service"] == "api"
    assert 0.0 <= candidates[0]["score"] <= 1.0
    top = candidates[0]["components"]
    assert top["earliest_anomaly"] == pytest.approx(1.0)  # tie broken by service name
    assert top["deepest_failing_span"] == pytest.approx(1.0)  # depth 1/1
    assert top["error_log_density"] == pytest.approx(0.6)
    assert candidates[1]["components"]["deepest_failing_span"] == pytest.approx(0.0)
    assert confidence == pytest.approx(candidates[0]["score"] / (candidates[0]["score"] + candidates[1]["score"]), abs=1e-3)


def test_no_failing_spans_still_ranks_by_anomaly_and_logs():
    anomalies = [_anom("api", 100.0), _anom("db-service", 200.0)]
    candidates, _ = engine._score_root_causes(anomalies, [], [], CFG, (0.0, 600.0))
    assert [c["service"] for c in candidates][:2] == ["api", "db-service"]
    assert candidates[0]["components"]["earliest_anomaly"] == pytest.approx(1.0)
    assert candidates[1]["components"]["earliest_anomaly"] < 1.0  # penalized by lag


def test_zero_evidence_yields_zero_scores_and_confidence():
    candidates, confidence = engine._score_root_causes([], [], [], CFG, (0.0, 600.0))
    assert candidates == []
    assert confidence == 0.0


def test_weights_from_config_change_ranking():
    # heavily favoring error log density flips the winner
    heavy = {**CFG, "weights": {"earliest_anomaly": 0.0, "deepest_failing_span": 0.0, "error_log_density": 1.0}}
    anomalies = [_anom("api", 100.0), _anom("frontend", 100.0)]
    failing = [_fail("api", "s1", 1), _fail("frontend", "s0", 0)]
    logs = [_log("api")] * 2 + [_log("frontend")] * 8
    candidates, _ = engine._score_root_causes(anomalies, failing, logs, heavy, (0.0, 600.0))
    assert candidates[0]["service"] == "frontend"  # 0.8 vs 0.2

    # equal per-service log share -> earliest anomaly decides
    logs = [_log("api")] * 5 + [_log("frontend")] * 5
    candidates, _ = engine._score_root_causes(anomalies, failing, logs, CFG, (0.0, 600.0))
    assert candidates[0]["service"] == "api"  # deepest span breaks the tie


def test_confidence_bounded_and_candidates_ranked():
    anomalies = [_anom("api", 100.0), _anom("frontend", 130.0)]
    failing = [_fail("api", "s1", 1)]
    logs = [_log("api")] * 3
    candidates, confidence = engine._score_root_causes(anomalies, failing, logs, CFG, (0.0, 600.0))
    assert candidates[0]["rank"] == 1 and candidates[1]["rank"] == 2
    assert candidates[0]["score"] >= candidates[1]["score"]
    assert 0.0 <= confidence <= 1.0
    assert all(isinstance(c["evidence"], list) and c["evidence"] for c in candidates)


def test_sub_step_lag_is_simultaneous_and_deeper_service_wins():
    # The 15s metric grid cannot order anomalies closer than one step: the
    # frontend's p95 anomaly can land one sample before the api's anomaly that
    # actually caused it. Inside one step they tie, and the deeper (callee)
    # service wins.
    depths = {"frontend": 0, "api": 1}
    anomalies = [
        _anom("frontend", 100.0, "p95_latency_s"),
        _anom("api", 115.0, "p95_latency_s"),  # exactly one 15s step later
    ]
    candidates, confidence = engine._score_root_causes(
        anomalies, [], [], CFG, (0.0, 600.0), service_depths=depths
    )
    assert [c["service"] for c in candidates] == ["api", "frontend"]
    assert candidates[0]["components"]["earliest_anomaly"] == pytest.approx(1.0)
    assert candidates[1]["components"]["earliest_anomaly"] == pytest.approx(1.0)
    assert confidence == pytest.approx(0.5)
    api_evidence = " ".join(candidates[0]["evidence"])
    assert "within one 15s sample" in api_evidence
    assert "span depth in trace tree: 1" in api_evidence

    # Beyond the step tolerance the earlier anomaly is still penalized...
    anomalies = [
        _anom("frontend", 100.0, "p95_latency_s"),
        _anom("api", 116.0, "p95_latency_s"),  # 1s beyond one step
    ]
    candidates, _ = engine._score_root_causes(
        anomalies, [], [], CFG, (0.0, 600.0), service_depths=depths
    )
    assert candidates[0]["service"] == "frontend"
    assert candidates[1]["components"]["earliest_anomaly"] < 1.0


def test_deepest_anomalous_service_breaks_multiway_tie():
    anomalies = [
        _anom("frontend", 100.0, "p95_latency_s"),
        _anom("api", 115.0, "p95_latency_s"),
        _anom("db-service", 115.0, "cpu_percent"),
    ]
    depths = {"frontend": 0, "api": 1, "db-service": 2}
    candidates, confidence = engine._score_root_causes(
        anomalies, [], [], CFG, (0.0, 600.0), service_depths=depths
    )
    assert [c["service"] for c in candidates] == ["db-service", "api", "frontend"]
    assert confidence == pytest.approx(1 / 3, abs=1e-3)
