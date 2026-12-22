"""TraceLink demo load generator.

Deterministic cadence: GET /checkout at a fixed rate (LOADGEN_RPS, default 1.0);
every 4th request uses tier=premium (api does 150 ms of extra work). No jitter
on purpose: the Phase 5 evaluation must be reproducible.
"""

from __future__ import annotations

import os
import sys
import time

import httpx

RPS = float(os.getenv("LOADGEN_RPS", "1.0"))
TARGET = os.getenv("LOADGEN_TARGET", "http://frontend:8000")


def main() -> None:
    period = 1.0 / RPS if RPS > 0 else 1.0
    line = "-" * 32
    print(f"loadgen starting url={TARGET} rps={RPS}", flush=True)
    with httpx.Client(timeout=15.0) as client:
        i = 0
        next_t = time.monotonic() + period
        while True:
            tier = "premium" if i % 4 == 0 else "standard"
            try:
                response = client.get(f"{TARGET}/checkout", params={"tier": tier})
                if response.status_code >= 500:
                    print(
                        f"loadgen.request_failed status={response.status_code} tier={tier}",
                        file=sys.stderr,
                        flush=True,
                    )
            except httpx.RequestError as exc:
                print(f"loadgen.request_error error={exc!r}", file=sys.stderr, flush=True)
            i += 1
            delay = next_t - time.monotonic()
            time.sleep(delay if delay > 0 else 0.0)
            next_t += period


if __name__ == "__main__":
    main()
