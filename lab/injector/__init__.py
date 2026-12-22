"""TraceLink fault injector (Phase 2).

- `state.py`: fault-state (active_faults.json, read by the running services)
  and ground-truth (faults.jsonl) persistence, stdlib-only, Linux-safe.
- `cli.py`: the `inject --service ... --fault ... --duration ...` CLI.

Run it from anywhere:
    cd tracelink/lab && python3 -m injector.cli inject \
        --service api --fault cpu --duration 60 --no-wait
"""

from .state import register_fault  # noqa: F401  (public convenience)
