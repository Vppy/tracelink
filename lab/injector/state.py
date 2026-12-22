"""Fault-state and ground-truth persistence for the TraceLink fault injector.

Two files cooperate:
- ``lab/state/active_faults.json`` (bind-mounted into all demo services):
  a JSON *list* of unexpired faults. Services re-read it on every request
  (see ``lab/app/common.py::fault_effects``); writes are atomic (tmp+rename)
  and serialized with an flock so concurrent injections cannot clobber.
- ``faults.jsonl`` (repo root): append-only ground truth, one JSON object per
  injection. The Phase 5 evaluation compares engine output against this file.

Ground-truth record schema (stable contract, also used by Phase 3/5):
    {"id":"api-latency-<start_ms>","service":"api","type":"latency",
     "start":"2026-10-23T12:00:00.000Z","end":"2026-10-23T12:01:00.000Z",
     "params":{"extra_ms":400}}
"""

from __future__ import annotations

import fcntl
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ACTIVE_PATH = REPO_ROOT / "lab" / "state" / "active_faults.json"
DEFAULT_GROUND_PATH = REPO_ROOT / "faults.jsonl"

UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def to_iso(d: datetime) -> str:
    """ISO-8601 UTC with millisecond precision and trailing Z."""
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None


def read_active(path: Path) -> list[dict]:
    """Tolerant read: empty list when missing/corrupt."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def live_faults(faults: list[dict], now: datetime) -> list[dict]:
    """Drop records whose end is in the past (or unparseable)."""
    out = []
    for fault in faults:
        end = parse_iso(fault.get("end", ""))
        if end is not None and end > now:
            out.append(fault)
    return out


def _atomic_write(path: Path, data) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def register_fault(
    active_path: Path,
    ground_path: Path,
    service: str,
    fault_type: str,
    duration_s: float,
    params: dict | None = None,
    now: datetime | None = None,
) -> dict:
    """Upsert one fault window into the active file and append ground truth.

    Expired entries are pruned on every call, so re-running an injection
    cleans up leftovers automatically. Returns the ground-truth record.
    """
    now = now or now_utc()
    end = now + timedelta(seconds=max(0.001, float(duration_s)))
    record = {
        "id": f"{service}-{fault_type}-{int(now.timestamp() * 1000)}",
        "service": service,
        "type": fault_type,
        "start": to_iso(now),
        "end": to_iso(end),
        "params": dict(params or {}),
    }
    active_path = Path(active_path)
    active_path.parent.mkdir(parents=True, exist_ok=True)
    ground_path = Path(ground_path)
    if not ground_path.exists():
        ground_path.parent.mkdir(parents=True, exist_ok=True)
        ground_path.touch()

    with open(active_path.parent / "injector.lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        faults = live_faults(read_active(active_path), now)
        faults.append(record)
        _atomic_write(active_path, faults)
    append_ground_truth(ground_path, record)
    return record


def append_ground_truth(ground_path: Path, record: dict) -> None:
    """Append one JSON line, flocked for safety with parallel injections."""
    with open(ground_path, "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(json.dumps(record, separators=(",", ":")) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def prune_expired(active_path: Path, now: datetime | None = None) -> int:
    """Rewrite the active file with only live faults; returns how many."""
    now = now or now_utc()
    kept = live_faults(read_active(active_path), now)
    _atomic_write(active_path, kept)
    return len(kept)
