"""Unit tests for the correlation engine's z-score anomaly detection."""

from correlate import engine


def _detect(values, *, min_delta=0.05, window_points=12, min_points=8, z=3.0, cooldown=60):
    return engine._rolling_anomalies(
        values,
        window_points=window_points,
        min_points=min_points,
        z_threshold=z,
        cooldown_s=cooldown,
        min_delta=min_delta,
        metric="error_rate",
        service="api",
    )


def test_flat_baseline_then_spike_is_anomaly():
    values = [(i * 15.0, 0.0) for i in range(20)] + []  # flat 0
    values = [(i * 15.0, 0.0 if i < 9 else 0.4) for i in range(20)]
    anomalies = _detect(values, min_delta=0.05)
    # spike from a perfectly flat baseline (std=0, value>mean) must be flagged
    assert len(anomalies) == 1
    assert anomalies[0]["ts"] == values[9][0]  # first sample with >=8 history points
    assert anomalies[0]["z"] == 999.0  # inf, capped
    assert anomalies[0]["service"] == "api"


def test_sustained_fault_collapses_to_first_hit():
    # baseline zeros then 40 samples of a perfectly steady 0.4 (a sustained,
    # jitter-free fault): only the first crossing can be anomalous — after
    # that the trailing window's mean equals the plateau
    values = [(i * 15.0, 0.0 if i < 16 else 0.4) for i in range(56)]
    anomalies = _detect(values, min_delta=0.05)
    starts = [a["ts"] for a in anomalies]
    assert starts == [values[16][0]]
    assert starts[0] - values[15][0] == 15.0  # flagged at the first plateau sample


def test_no_anomaly_without_history():
    values = [(i * 15.0, 5.0 if i == 3 else 0.0) for i in range(6)]
    assert _detect(values) == []  # fewer than min_points of history


def test_noisy_baseline_stays_quiet():
    import random

    rng = random.Random(7)  # deterministic seed
    values = [(i * 15.0, 0.25 + rng.uniform(-0.02, 0.02)) for i in range(40)]
    assert _detect(values, min_delta=0.05) == []


def test_statistically_large_but_practically_small_spike_is_ignored():
    # ~1% jitter against a ~0% baseline: z is huge, but the change is noise
    values = [(i * 15.0, 0.0 if i < 10 else 1.0) for i in range(20)]
    assert _detect(values, min_delta=20.0) == []
    assert _detect(values, min_delta=0.05) != []  # same series, small floor fires


def test_analyze_uses_service_and_metric_labels_and_min_delta():
    cfg = engine.load_config()
    cfg["analysis"]["min_delta"] = {"error_rate": 0.05, "cpu_percent": 20.0}

    class FakeProm:
        def query_range(self, expr, start_s, end_s, step_s=15):
            if expr == engine.METRIC_EXPRS["error_rate"]:
                return [
                    {"metric": {"service": "api"}, "values": [(i * 15.0, 0.0 if i < 12 else 1.0) for i in range(20)]},
                    {"metric": {"service": "db-service"}, "values": [(i * 15.0, 0.0) for i in range(20)]},
                ]
            if expr == engine.METRIC_EXPRS["cpu_percent"]:
                return [
                    {"metric": {"service": "api"}, "values": [(i * 15.0, 0.0 if i < 12 else 1.0) for i in range(20)]},
                ]
            return []

    anomalies = engine.analyze(FakeProm(), 0, 300, cfg)
    assert [(a["service"], a["metric"]) for a in anomalies] == [("api", "error_rate")]
    assert anomalies[0]["value"] == 1.0


def test_sparse_error_rate_series_is_zero_filled_before_detection():
    """A service's first-ever 5xx: Prometheus omits the earlier zero steps,
    so the series only starts at the fault. The quiet baseline must still be
    reconstructed as zeros for the rolling detector."""
    cfg = engine.load_config()
    cfg["analysis"]["min_delta"] = {"error_rate": 0.05}

    class SparseProm:
        def query_range(self, expr, start_s, end_s, step_s=15):
            if expr == engine.METRIC_EXPRS["error_rate"]:
                return [
                    {
                        "metric": {"service": "frontend"},
                        # no samples at 1000..1285: the 5xx counter did not exist yet
                        "values": [(1300.0, 0.4), (1315.0, 0.6), (1330.0, 0.7)],
                    }
                ]
            return []

    anomalies = engine.analyze(SparseProm(), 1000, 1330, cfg)
    assert [(a["service"], a["metric"], a["ts"]) for a in anomalies] == [
        ("frontend", "error_rate", 1300.0)
    ]
    assert anomalies[0]["z"] == 999.0
    assert anomalies[0]["value"] == 0.4


def test_zero_filled_keeps_real_samples_and_off_grid_points():
    values = [(1010.0, 0.5), (1030.0, 0.0), (1075.0, 0.9)]  # 1030 explicit zero, 1075 off-grid
    filled = engine._zero_filled(values, 1000, 1045, 15)
    assert filled == [
        (1000.0, 0.0),
        (1010.0, 0.5),
        (1015.0, 0.0),
        (1030.0, 0.0),
        (1045.0, 0.0),
        (1075.0, 0.9),
    ]


def test_analyze_respects_time_range():
    cfg = engine.load_config()
    cfg["analysis"]["min_delta"] = {"error_rate": 0.05}

    class FakeProm:
        def query_range(self, expr, start_s, end_s, step_s=15):
            # pretend the backend returned extra out-of-range samples anyway
            return [
                {"metric": {"service": "api"}, "values": [(j * 15.0, 0.0 if j < 12 else 1.0) for j in range(20)]},
            ]

    anomalies = engine.analyze(FakeProm(), 0, 60, cfg)
    assert anomalies == []  # all in-range samples are quiet
    anomalies = engine.analyze(FakeProm(), 0, 300, cfg)
    assert anomalies and anomalies[0]["ts"] >= 0
