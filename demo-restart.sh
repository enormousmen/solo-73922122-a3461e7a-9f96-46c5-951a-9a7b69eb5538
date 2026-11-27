#!/usr/bin/env bash
# Demonstrate that session ids are never re-issued across a service restart:
# late advertisements / end-of-RIB markers from before the restart get 409,
# while the freshly issued session is served normally.
#
# Usage:  ./demo-restart.sh                 # manages `docker compose` itself
#         COMPOSE="docker compose" SERVICE=bgp-drill ./demo-restart.sh
#
# Requires curl, jq and a working `docker compose`. Run from the repo root.
set -euo pipefail
cd "$(dirname "$0")"

COMPOSE="${COMPOSE:-docker compose}"
SERVICE="${SERVICE:-bgp-drill}"
BASE="${BASE:-http://127.0.0.1:8000}"
STATE_FILE="${STATE_FILE:-/data/session-state.json}"

api() {
  local method=$1 path=$2 data=${3:-}
  if [[ -n "$data" ]]; then
    curl -sS -X "$method" "$BASE$path" -H 'content-type: application/json' -d "$data"
  else
    curl -sS -X "$method" "$BASE$path"
  fi
}

# Like api, but append the HTTP status code on its own line.
apiw() {
  local method=$1 path=$2 data=${3:-}
  if [[ -n "$data" ]]; then
    curl -sS -X "$method" "$BASE$path" -H 'content-type: application/json' -d "$data" \
      -w '\nHTTP %{http_code}\n'
  else
    curl -sS -X "$method" "$BASE$path" -w '\nHTTP %{http_code}\n'
  fi
}

section() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
note()    { printf '\033[2m%s\033[0m\n' "$*"; }

wait_healthy() {
  for _ in $(seq 1 60); do
    if curl -sf "$BASE/health" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  echo "service did not become healthy at $BASE" >&2
  exit 1
}

section "0. Start the drill service (named volume keeps the session state)"
$COMPOSE up --build -d
wait_healthy
api POST /reset >/dev/null
P=$(api GET /neighbors/primary | jq -r .session_id)
note "primary session before restart: $P"

section "1. Session $P advertises a route"
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"192.0.2.1\"}" \
  | jq -c '{prefix,confirmed}'
api GET "/route?destination=203.0.113.10" | jq -c '{reachable,next_hop,neighbor}'

section "2. Restart the service (the data volume is kept)"
$COMPOSE restart "$SERVICE"
wait_healthy
P2=$(api GET /neighbors/primary | jq -r .session_id)
note "primary session after restart:  $P2"
if [[ "$P2" -le "$P" ]]; then
  echo "FAIL: session id $P2 was re-issued (previous round used $P)" >&2
  exit 1
fi
note "monotonic: $P2 > $P — ids from the previous round are never re-issued"

section "3. Late messages from the old session $P are rejected with 409"
note "  old advertisement:"
apiw POST /neighbors/primary/advertise \
  "{\"session_id\":$P,\"prefix\":\"198.51.100.0/24\",\"next_hop\":\"192.0.2.9\"}"
note "  old end-of-RIB:"
apiw POST /neighbors/primary/end-of-rib "{\"session_id\":$P}"

section "4. The new session $P2 is served normally"
apiw POST /neighbors/primary/advertise \
  "{\"session_id\":$P2,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"192.0.2.1\"}"
api GET "/route?destination=203.0.113.10" | jq -c '{reachable,next_hop,neighbor}'

section "5. Session state on the data volume"
$COMPOSE exec -T "$SERVICE" cat "$STATE_FILE" 2>/dev/null \
  || note "  (docker compose exec unavailable; state file is $STATE_FILE in the container)"

section "Done"
note "restart again or rebuild the container — the ids keep climbing."
note "'docker compose down -v' deletes the volume and with it this guarantee."
