#!/usr/bin/env bash
# TraceLink Phase 2 acceptance check.
# Injects each fault type (latency, errors, cpu) on the api service and asserts
# that metrics (Prometheus), logs (Loki), and traces (Tempo) visibly change,
# plus ground truth (faults.jsonl) rows.
# Exit 0 only if everything passes. Requires the Phase 1 stack to be up.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROM=http://localhost:19090
LOKI=http://localhost:3100
TEMPO=http://localhost:3200
PYTHON=${PYTHON:-python3}
FAIL=0

pass() { echo "PASS: $*"; }
fail() { echo "FAIL: $*"; FAIL=1; }
need() { command -v "$1" >/dev/null 2>&1 || { echo "missing tool: $1"; exit 2; }; }
need curl; need jq; need "$PYTHON"

promq() {
  curl -fsS --get --data-urlencode "query=$1" "$PROM/api/v1/query" 2>/dev/null \
    | jq -r '.data.result // [] | .[0].value[1] // empty'
}

# wait_for <name> <prom-expr> <op> <threshold> [tries=25]
wait_for() {
  local name="$1" expr="$2" op="$3" thr="$4" tries="${5:-25}" n val=""
  for ((n = 1; n <= tries; n++)); do
    val="$(promq "$expr")"
    if [ -n "$val" ] && awk -v a="$val" -v b="$thr" -v o="$op" 'BEGIN{
        if (o==">") exit !(a>b); if (o==">=") exit !(a>=b);
        if (o=="<") exit !(a<b); if (o=="==") exit !(a==b) }' 2>/dev/null; then
      pass "$name (value=$val $op $thr)"
      return 0
    fi
    sleep 3
  done
  fail "$name never became $op $thr (last value=${val:-none})"
  return 1
}

loki_count() {
  curl -fsS --get --data-urlencode "query=$1" --data-urlencode 'limit=50' \
    "$LOKI/loki/api/v1/query_range" 2>/dev/null \
    | jq -r '[.data.result[]?.values[][1]] | length'
}

loki_wait_for() { # <name> <logql expr> <min lines> [tries=25]
  local name="$1" q="$2" min="$3" tries="${4:-25}" n c=""
  for ((n = 1; n <= tries; n++)); do
    c="$(loki_count "$q")"
    if [ -n "$c" ] && [ "$c" -ge "$min" ]; then
      pass "$name (lines=$c >= $min)"
      return 0
    fi
    sleep 3
  done
  fail "$name (wanted >= $min lines, got ${c:-0})"
  return 1
}

tempo_count() { # <trq query> -> number of traces found by /api/search
  curl -fsS --get --data-urlencode "q=$1" --data-urlencode 'limit=20' \
    "$TEMPO/api/search" 2>/dev/null | jq -r '.traces // [] | length'
}

tempo_wait_for() { # <name> <traceql> <min traces> [tries=25]
  local name="$1" q="$2" min="$3" tries="${4:-25}" n c="" raw
  for ((n = 1; n <= tries; n++)); do
    c="$(tempo_count "$q")"
    if [ -n "$c" ] && [ "$c" -ge "$min" ]; then
      pass "$name (traces=$c >= $min)"
      return 0
    fi
    sleep 3
  done
  raw="$(curl -fsS --get --data-urlencode "q=$q" --data-urlencode 'limit=3' "$TEMPO/api/search" 2>/dev/null | head -c 300)"
  fail "$name (wanted >= $min, got ${c:-0}) last=$raw"
  return 1
}

INJ() {
  (cd "$ROOT/lab" && "$PYTHON" -m injector.cli inject --no-wait "$@") >/tmp/v2_inject.json
  jq -e . /tmp/v2_inject.json >/dev/null || { fail "injector produced no record"; return 1; }
}

echo "== stack up? =="
for svc in 18080 18081 18082; do
  curl -fsS -o /dev/null --max-time 5 "http://localhost:$svc/healthz" \
    && pass "service :$svc healthy" \
    || { fail "service :$svc not reachable (is the Phase 1 stack up?)"; exit 1; }
done

# clear runtime fault state (ground truth is preserved)
echo "[]" > "$ROOT/lab/state/active_faults.json" && pass "active fault state cleared"

GROUND0=$(grep -c '' "$ROOT/faults.jsonl" 2>/dev/null || echo 0)

echo "== fault 1/3: latency on api (40s window, +400ms) =="
INJ --service api --fault latency --duration 40 --extra-ms 400 \
  && pass "injected latency fault" || fail "injector call failed for latency"
wait_for "prom: api p95 latency > 300ms" \
  'histogram_quantile(0.95, sum by (le, service) (rate(tracelink_request_latency_seconds_bucket{service="api"}[30s])))' \
  '>' 0.3
loki_wait_for "loki: api log lines with duration_ms>=350" \
  '{service_name="api"} | json | duration_ms >= 350' 1
tempo_wait_for "tempo: api traces with duration>300ms" \
  '{resource.service.name="api" && duration>300ms}' 1

echo "== fault 2/3: errors on api (40s window) =="
INJ --service api --fault errors --duration 40 \
  && pass "injected errors fault" || fail "injector call failed for errors"
wait_for "prom: api 5xx rate > 0" \
  'sum(rate(tracelink_requests_total{service="api",status=~"5.."}[30s]))' '>=' 0.05
loki_wait_for "loki: ERROR lines from api" \
  '{service_name="api"} | json | level="ERROR"' 2
tempo_wait_for "tempo: error spans in api traces" \
  '{resource.service.name="api" && status=error}' 1

echo "== fault 3/3: cpu on api (40s window, 400ms busy per request) =="
INJ --service api --fault cpu --duration 40 --cpu-ms 400 \
  && pass "injected cpu fault" || fail "injector call failed for cpu"
wait_for "prom: api process cpu gauge > 25%" \
  'tracelink_process_cpu_percent{service="api"}' '>' 25 40
loki_wait_for "loki: api log lines with duration_ms>=350 (cpu burn visible)" \
  '{service_name="api"} | json | duration_ms >= 350' 1
tempo_wait_for "tempo: api traces with duration>300ms (cpu burn in durations)" \
  '{resource.service.name="api" && duration>300ms}' 1

echo "== ground truth =="
GROUND1=$(grep -c '' "$ROOT/faults.jsonl" 2>/dev/null || echo 0)
DELTA=$((GROUND1 - GROUND0))
if [ "$DELTA" -eq 3 ]; then
  pass "faults.jsonl gained exactly 3 ground-truth rows (total=$GROUND1)"
else
  fail "expected 3 new faults.jsonl rows, got delta=$DELTA"
fi
LAST3=$(tail -3 "$ROOT/faults.jsonl" | jq -r '.type' | tr '\n' ' ' | xargs)
if [ "$LAST3" = "latency errors cpu" ]; then
  pass "ground truth types (=latency errors cpu) match injections"
else
  fail "unexpected ground truth types: $LAST3"
fi

echo "== post-state sanity =="
sleep 45
wait_for "prom: api p95 back under 300ms after faults" \
  'histogram_quantile(0.95, sum by (le, service) (rate(tracelink_request_latency_seconds_bucket{service="api"}[30s])))' \
  '<' 0.3 30

echo
echo "== summary =="
if [ "$FAIL" -eq 0 ]; then
  echo "PHASE 2 ACCEPTANCE: ALL CHECKS PASSED"
else
  echo "PHASE 2 ACCEPTANCE: FAILURES PRESENT"
fi
exit $FAIL
