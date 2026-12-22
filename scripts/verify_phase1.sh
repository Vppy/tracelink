#!/usr/bin/env bash
# TraceLink Phase 1 acceptance check.
# Brings the lab stack up and verifies the acceptance criteria:
#   1. Prometheus holds metrics via pull
#   2. Loki holds structured JSON logs (service/level/ts/trace_id) for one request
#   3. Tempo serves the very same trace_id as one multi-service trace
#   4. Grafana has provisioned datasources + dashboard
# Exit code 0 only if everything passes.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE="docker compose -f $ROOT/lab/docker-compose.yml"
FAIL=0

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAIL=1; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing tool: $1"; exit 2; }; }
need docker; need curl; need jq

echo "== building/starting the lab stack =="
$COMPOSE up -d --build || { echo "compose up failed"; exit 1; }

echo "== waiting for endpoints =="
poll() { # url name tries
  local url="$1" name="$2" tries="${3:-90}" n
  for ((n = 1; n <= tries; n++)); do
    if curl -fsS -o /dev/null --max-time 3 "$url" 2>/dev/null; then
      pass "$name is ready"
      return 0
    fi
    sleep 2
  done
  fail "$name did not become ready ($url)"
  return 1
}
poll "http://localhost:13133/" "otel-collector"
poll "http://localhost:19090/-/ready" "prometheus"
poll "http://localhost:3100/ready" "loki"
poll "http://localhost:3200/ready" "tempo"
poll "http://localhost:13000/api/health" "grafana"
poll "http://localhost:18080/healthz" "frontend"
poll "http://localhost:18081/healthz" "api"
poll "http://localhost:18082/healthz" "db-service"

echo "== one request through the 3-service path =="
RESP="$(curl -fsS --max-time 15 "http://localhost:18080/checkout?tier=premium" 2>/dev/null || true)"
[ -n "$RESP" ] || RESP="$(curl -fsS --max-time 15 "http://localhost:18080/checkout?tier=premium")"
TRACE_ID=$(echo "$RESP" | jq -r '.trace_id // empty')
if [[ "$TRACE_ID" =~ ^[0-9a-f]{32}$ ]]; then
  pass "frontend response carries trace_id=$TRACE_ID"
else
  fail "frontend response has no trace_id: $RESP"
fi

echo "-> giving pipelines ~10s to export (prom scrape 5s, otlp batch 2s)"
sleep 10

echo "== metrics: Prometheus pull =="
PROM_HITS=$(curl -fsS --get --data-urlencode 'query=tracelink_requests_total' \
  http://localhost:19090/api/v1/query | jq -r '.data.result | length')
PROM_SERVICES=$(curl -fsS --get --data-urlencode 'query=tracelink_requests_total' \
  http://localhost:19090/api/v1/query | jq -r '[.data.result[].metric.service] | unique | length')
if [ "${PROM_HITS:-0}" -ge 3 ] && [ "${PROM_SERVICES:-0}" -ge 3 ]; then
  pass "prometheus has tracelink_requests_total for all 3 services"
else
  fail "prometheus metrics missing (series=$PROM_HITS services=$PROM_SERVICES)"
fi

P95=$(curl -fsS --get --data-urlencode \
  'query=histogram_quantile(0.95, sum by (le, service) (rate(tracelink_request_latency_seconds_bucket[2m])))' \
  http://localhost:19090/api/v1/query | jq -r '.data.result | length')
if [ "${P95:-0}" -ge 1 ]; then
  pass "p95-latency series present (histogram buckets scraped)"
else
  fail "p95-latency series not present"
fi

CPUQ=$(curl -fsS --get --data-urlencode 'query=tracelink_process_cpu_percent' \
  http://localhost:19090/api/v1/query | jq -r '.data.result | length')
if [ "${CPUQ:-0}" -ge 3 ]; then
  pass "cpu gauge present for the services"
else
  fail "cpu gauge missing (series=$CPUQ)"
fi

echo "== logs: structured JSON with trace_id in Loki =="
LOGQ='{service_name=~".+"}'
LOG_LINES=$(curl -fsS --get --data-urlencode "query=$LOGQ" --data-urlencode 'limit=10' \
  http://localhost:3100/loki/api/v1/query_range | jq -r '[.data.result[].values[][1]] | length')
LOG_RAW=$(curl -fsS --get --data-urlencode "query=$LOGQ" --data-urlencode 'limit=10' \
  http://localhost:3100/loki/api/v1/query_range | jq -r '[.data.result[].values[][1]] | join("\n")')
if [ "${LOG_LINES:-0}" -ge 3 ] && echo "$LOG_RAW" | grep -q '"trace_id":"'; then
  pass "loki holds structured JSON log lines with trace_id (lines=$LOG_LINES)"
else
  fail "loki logs missing or not structured JSON (lines=$LOG_LINES)"
fi
for SVC in frontend api db-service; do
  SVC_LINES=$(curl -fsS --get --data-urlencode "query={service_name=\"$SVC\"}" \
    --data-urlencode 'limit=1' http://localhost:3100/loki/api/v1/query_range 2>/dev/null \
    | jq -r '.data.result | length')
  if [ "${SVC_LINES:-0}" -ge 1 ]; then
    pass "log stream for service=$SVC exists"
  else
    fail "no log stream for service=$SVC"
  fi
done
echo "$LOG_RAW" | grep -q '"level":"' \
  && pass "log lines carry level field" || fail "log lines missing level field"

echo "== same trace_id in logs of all services =="
sleep 5
TQ="{service_name=~\".+\"} | json | trace_id=\"$TRACE_ID\""
T_LINES=$(curl -fsS --get --data-urlencode "query=$TQ" --data-urlencode 'limit=100' \
  http://localhost:3100/loki/api/v1/query_range \
  | jq -r '[.data.result[].values[][1]] | length')
T_SERVICES=$(curl -fsS --get --data-urlencode "query=$TQ" --data-urlencode 'limit=100' \
  http://localhost:3100/loki/api/v1/query_range \
  | jq -r '[.data.result[].stream.service_name] | unique | length')
if [ "${T_LINES:-0}" -ge 2 ]; then
  pass "log lines for the request trace_id exist (lines=$T_LINES)"
else
  fail "no Loki log lines for trace_id=$TRACE_ID"
fi
if [ "${T_SERVICES:-0}" -eq 3 ]; then
  pass "same trace_id appears in logs of all 3 services"
else
  fail "trace_id expected in 3 services' logs, got $T_SERVICES"
fi

echo "== traces: Tempo serves the same trace id =="
T_HTTP=$(curl -fsS -o /tmp/tl_trace.json -w '%{http_code}' "http://localhost:3200/api/traces/$TRACE_ID" 2>/dev/null)
if [ "$T_HTTP" = "200" ]; then
  pass "tempo returns the trace"
else
  fail "tempo trace fetch failed http=$T_HTTP id=$TRACE_ID"
fi
SERVICES_IN_TRACE=$(jq -r '
  [.batches[].resource.attributes[]
    | select(.key == "service.name") | .value.stringValue]
  | unique | length' /tmp/tl_trace.json 2>/dev/null || echo 0)
if [ "$SERVICES_IN_TRACE" -eq 3 ]; then
  pass "trace spans cover frontend -> api -> db-service"
else
  fail "expected 3 services in trace, got $SERVICES_IN_TRACE"
fi

echo "== grafana: provisioned datasources and dashboard =="
DS=$(curl -fsS -u admin:admin http://localhost:13000/api/datasources | jq -r 'length')
DASH=$(curl -fsS -u admin:admin 'http://localhost:13000/api/search?query=TraceLink%20Overview' | jq -r 'length')
if [ "${DS:-0}" -ge 3 ]; then
  pass "grafana datasources provisioned (count=$DS)"
else
  fail "grafana datasources not provisioned (count=$DS)"
fi
if [ "${DASH:-0}" -ge 1 ]; then
  pass "grafana dashboard 'TraceLink Overview' provisioned"
else
  fail "grafana dashboard not provisioned"
fi

echo
echo "== summary =="
if [ "$FAIL" -eq 0 ]; then
  echo "PHASE 1 ACCEPTANCE: ALL CHECKS PASSED"
  echo "Open Grafana: http://localhost:13000 (admin/admin), dashboard TraceLink Overview"
else
  echo "PHASE 1 ACCEPTANCE: FAILURES PRESENT"
  echo "-- recent container logs (tail) --"
  $COMPOSE ps
  $COMPOSE logs --tail 30 otel-collector tempo loki prometheus grafana frontend api db-service || true
fi
exit $FAIL
