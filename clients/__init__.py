"""HTTP API clients for the observability backends (Phase 3).

Small, transport-injectable wrappers: each client accepts an ``httpx.Client``
so tests can substitute recorded fixtures without the live stack.
"""

from .loki import LokiClient
from .prometheus import PrometheusClient
from .tempo import TempoClient

__all__ = ["LokiClient", "PrometheusClient", "TempoClient"]
