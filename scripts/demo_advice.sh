#!/usr/bin/env bash
# Practice 8 demo with the mock advisor: the agent suggests, the operator decides (README, «Совет оператору»).
#
#     scripts/demo_advice.sh [BASE_URL]          # default http://127.0.0.1:8000, the service must be running
#
# Needs only curl and python3; no LLM, no key. Without OWM_API_KEY the weather Job ends with
# SERVICE_CONFIGURATION_ERROR and the advisor suggests check_configuration; with a key it is done -> no_action.
# Every step checks the HTTP status: the script exits with an error if the service does not behave as documented.
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
RUN="demo-$(date +%s)-$$"
OUT="$(mktemp)"
trap 'rm -f "$OUT"' EXIT

step() { printf '\n== %s\n' "$*"; }

# call EXPECTED_STATUS METHOD PATH [JSON_BODY] [extra curl args...]
call() {
  local expected="$1" method="$2" path="$3" body="${4:-}"; shift 4 || shift $#
  local args=(-s -o "$OUT" -w '%{http_code}' -X "$method" "$BASE$path")
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' -d "$body")
  local status
  status="$(curl "${args[@]}" "$@")"
  printf '%s %s -> HTTP %s\n' "$method" "$path" "$status"
  python3 -m json.tool --no-ensure-ascii "$OUT" | head -40
  if [ "$status" != "$expected" ]; then
    echo "UNEXPECTED: wanted HTTP $expected" >&2
    exit 1
  fi
}

field() { python3 -c "import json,sys; d=json.load(open('$OUT')); print(eval('d' + sys.argv[1]))" "$1"; }

step "1. The service is ready"
call 200 GET /health/ready

step "2. A weather Job (it is finished at once: synchronous execution)"
call 201 POST /jobs '{"operation":"get_weather","params":{"city":"Yekaterinburg","country":"RU"}}' \
  -H "Idempotency-Key: $RUN-job" -H "X-Correlation-Id: $RUN-create"
JOB_ID="$(field '["id"]')"
cp "$OUT" "$OUT.job"

step "3. Reading the Job does not analyse it: no proposal yet"
call 404 GET "/jobs/$JOB_ID/analysis"

step "4. The operator asks for the analysis (correlation id $RUN-analysis)"
call 201 POST "/jobs/$JOB_ID/analysis" "" -H "X-Correlation-Id: $RUN-analysis"
PROPOSAL_ID="$(field '["proposal"]["id"]')"
echo "proposal $PROPOSAL_ID: $(field '["proposal"]["action"]')" \
     "(confidence $(field '["proposal"]["confidence"]'), status $(field '["proposal"]["status"]'))"

step "5. Asking again returns the same proposal; the advisor is not called again"
call 200 POST "/jobs/$JOB_ID/analysis" ""

step "6. The operator accepts it with a comment (correlation id $RUN-decision)"
DECISION='{"choice":"accept","comment":"I will check the provider settings.","operator":"OP-17"}'
call 201 POST "/proposals/$PROPOSAL_ID/decision" "$DECISION" -H "X-Correlation-Id: $RUN-decision"
DECIDED_AT="$(field '["decision"]["decided_at"]')"

step "7. The answer was lost: the same request again returns the stored decision and its time"
call 200 POST "/proposals/$PROPOSAL_ID/decision" "$DECISION"
[ "$(field '["decision"]["decided_at"]')" = "$DECIDED_AT" ] || { echo "UNEXPECTED: decided_at changed" >&2; exit 1; }

step "8. Another operator tries the opposite: conflict, the first decision stays"
call 409 POST "/proposals/$PROPOSAL_ID/decision" '{"choice":"reject","comment":"No.","operator":"OP-2"}'

step "9. The next shift reads the proposal and the decision"
call 200 GET "/jobs/$JOB_ID/analysis"

step "10. The Job itself is unchanged"
call 200 GET "/jobs/$JOB_ID"
python3 - "$OUT" "$OUT.job" <<'PY'
import json, sys
now, before = (json.load(open(p)) for p in sys.argv[1:3])
assert now == before, "the Job changed"
print("Job unchanged: status", now["status"], "| error", (now["error"] or {}).get("code"))
PY
rm -f "$OUT.job"
printf '\nDemo finished: job %s, proposal %s\n' "$JOB_ID" "$PROPOSAL_ID"
