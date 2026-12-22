"""Phase 2: fault injector — state lifecycle, ground truth contract, CLI."""

import datetime as dt
import json

import pytest

import injector.cli as cli
from injector import state


def _utc(year, month, day, hour=0, minute=0, second=0):
    return dt.datetime(year, month, day, hour, minute, second, tzinfo=dt.timezone.utc)


def test_register_prunes_expired_and_appends_ground_truth(tmp_path):
    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    t0 = _utc(2026, 10, 23, 12, 0, 0)

    rec = state.register_fault(active, ground, "api", "latency", 60, {"extra_ms": 400}, now=t0)
    assert rec["id"].startswith("api-latency-")
    assert json.loads(active.read_text()) == [rec]
    assert [json.loads(line)["id"] for line in ground.read_text().splitlines()] == [rec["id"]]

    # later injection: the expired entry is pruned from ACTIVE, kept in ground truth
    rec2 = state.register_fault(
        active, ground, "api", "cpu", 30, {"cpu_ms": 400}, now=t0 + dt.timedelta(seconds=61)
    )
    active_now = json.loads(active.read_text())
    assert len(active_now) == 1 and active_now[0]["id"] == rec2["id"]
    ground_records = [json.loads(x) for x in ground.read_text().splitlines()]
    assert [r["type"] for r in ground_records] == ["latency", "cpu"]


def test_register_overlapping_faults_coexist(tmp_path):
    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    t0 = _utc(2026, 10, 23, 12, 0, 0)
    state.register_fault(active, ground, "api", "latency", 30, {}, now=t0)
    state.register_fault(active, ground, "api", "cpu", 30, {}, now=t0)
    assert len(json.loads(active.read_text())) == 2
    assert len(ground.read_text().splitlines()) == 2


def test_running_services_apply_what_the_injector_registered(tmp_path):
    """Closes the loop: lab/app/common.fault_effects honors injector output."""
    import common  # demo app module (lab/app on sys.path via conftest)

    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    t0 = _utc(2026, 10, 23, 12, 0, 0)
    state.register_fault(
        active, ground, "api", "latency", 30, {"extra_ms": 400}, now=t0
    )
    mid = t0 + dt.timedelta(seconds=5)
    effects = common.fault_effects("api", path=str(active), now=mid)
    assert effects["latency_ms"] == 400.0 and len(effects["fault_ids"]) == 1

    after = t0 + dt.timedelta(seconds=31)  # window expired
    assert common.fault_effects("api", path=str(active), now=after)["fault_ids"] == []


def test_cli_records_machine_readable_output(tmp_path, capsys):
    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    code = cli.main(
        [
            "inject", "--service", "api", "--fault", "errors", "--duration", "30",
            "--no-wait", "--active", str(active), "--ground", str(ground),
            "--fail-rate", "0.5",
        ]
    )
    assert code == 0
    stdout = capsys.readouterr().out
    record = json.loads(stdout.strip().splitlines()[-1])
    assert record["service"] == "api"
    assert record["type"] == "errors"
    assert record["params"] == {"fail_rate": 0.5}
    assert any(r["id"] == record["id"] for r in
               (json.loads(x) for x in ground.read_text().splitlines()))


def test_cli_rejects_unknown_service(tmp_path):
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "inject", "--service", "scheduler", "--fault", "cpu", "--duration", "30",
                "--active", str(tmp_path / "a.json"), "--ground", str(tmp_path / "g.jsonl"),
            ]
        )
    assert exc.value.code == 2


def test_ground_truth_line_matches_documented_contract(tmp_path):
    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    state.register_fault(
        active, ground, "db-service", "errors", 10, {"fail_rate": 1.0},
        now=_utc(2026, 1, 2, 3, 4, 5),
    )
    record = json.loads(ground.read_text().splitlines()[0])
    assert list(record.keys()) == ["id", "service", "type", "start", "end", "params"]
    assert record["service"] == "db-service"
    assert record["type"] == "errors"
    assert record["start"].endswith("Z") and record["end"].endswith("Z")
    assert record["end"] > record["start"]


def test_corrupt_active_file_recovers_cleanly(tmp_path):
    active = tmp_path / "active.json"
    ground = tmp_path / "faults.jsonl"
    active.write_text("{ not json")
    rec = state.register_fault(
        active, ground, "api", "cpu", 10, {"cpu_ms": 400}, now=_utc(2026, 10, 23, 1, 0, 0)
    )
    assert json.loads(active.read_text()) == [rec]
