"""Shared test setup.

Runs the demo-app modules in TEST_MODE: no OTLP exporters (spans go to an
in-memory exporter), no Prometheus HTTP server, faults file absent by default.
The lab stack itself remains untouched by unit tests.
"""

import io
import json
import logging
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
APP = ROOT / "lab" / "app"

os.environ.setdefault("TL_TEST", "1")
os.environ.setdefault("SERVICE_NAME", "test-service")
os.environ.setdefault("TL_DB_BASE_MS", "1")
sys.path.insert(0, str(ROOT))  # clients/ + correlate/ packages
sys.path.insert(0, str(APP))
sys.path.insert(0, str(ROOT / "lab"))  # injector package

# the demo services configure the root logger to INFO; mirror that here so the
# JsonFormatter-based capture handler below receives INFO records even when a
# test never imports a service module.
import logging

logging.getLogger().setLevel(logging.INFO)

import pytest


@pytest.fixture()
def json_capture():
    """Attach a capturing JSON-line handler; tests parse what was logged."""
    import common

    logging.getLogger().setLevel(logging.INFO)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(common.JsonFormatter())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        yield stream
    finally:
        root.removeHandler(handler)


@pytest.fixture(autouse=True)
def no_fault_file(monkeypatch):
    monkeypatch.delenv("TL_FAULT_FILE", raising=False)


def json_records(stream):
    out = []
    for line in stream.getvalue().splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out
