#!/usr/bin/env bash
# Walk through a primary-neighbor restart while inspecting the routing table.
#
# Usage:  ./demo.sh                      # against http://127.0.0.1:8000
#         BASE=http://host:8000 ./demo.sh
#
# Requires curl and jq. Real sleeps are used on purpose so the 5 s stale
# window is observed exactly as specified (no fake clock here).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"

api() {
  local method=$1 path=$2 data=${3:-}
  if [[ -n "$data" ]]; then
    curl -sS -X "$method" "$BASE$path" -H 'content-type: application/json' -d "$data"
  else
    curl -sS -X "$method" "$BASE$path"
  fi
}

section() { printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
note()    { printf '\033[2m%s\033[0m\n' "$*"; }

session_of() { api GET "/neighbors/$1" | jq -r '.session_id'; }

lookup() {
  api GET "/route?destination=$1" | jq -r '
    "  \(.destination) -> " +
    (if .reachable
     then "\(.next_hop)  via \(.neighbor) \(.prefix)" +
          (if .stale then "  [STALE, \(.expires_in_seconds)s left]" else "  [confirmed]" end)
     else "UNREACHABLE (\(.reason))" end)'
}

dump_routes() {
  api GET "$1" | jq -r '
    if (.routes | length) == 0 then "    (empty)"
    else .routes[] |
      "    \(.prefix) via \(.next_hop) [\(.neighbor)] " +
      (if .stale then "STALE(\(.expires_in_seconds)s)" else "confirmed" end)
    end'
}

section "0. Reset"
api POST /reset >/dev/null
api GET /neighbors | jq -c '.neighbors[]'

P=$(session_of primary)
B=$(session_of backup)
note "primary session=$P, backup session=$B"

section "1. Both neighbors advertise; primary also carries a default route"
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P,\"prefix\":\"198.51.100.0/24\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P,\"prefix\":\"0.0.0.0/0\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
api POST /neighbors/backup/advertise \
  "{\"session_id\":$B,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"198.51.100.1\"}" >/dev/null
note "  inventory:"
dump_routes /routes
note "  lookups — same prefix: confirmed + primary wins; otherwise longest prefix:"
lookup 203.0.113.10
lookup 198.51.100.10
lookup 8.8.8.8

section "2. Primary disconnects: its routes become stale for 5 s"
api POST /neighbors/primary/disconnect | jq -c '{name,connected,newly_stale_routes}'
note "  203.0.113.10 now has a confirmed backup route and wins immediately."
note "  198.51.100.10 and 8.8.8.8 exist only on primary, so the stale routes are still used."
lookup 203.0.113.10
lookup 198.51.100.10
lookup 8.8.8.8

section "3. Primary's next hop goes unreachable"
api PUT /next-hops/192.0.2.1 '{"reachable":false}' | jq -c .
note "  stale primary routes are filtered out; 203.0.113.10 survives on backup:"
lookup 203.0.113.10
lookup 198.51.100.10
api PUT /next-hops/192.0.2.1 '{"reachable":true}' >/dev/null
note "  primary next hop restored:"
lookup 198.51.100.10

section "4. Wait past the 5 s stale window (routes expire individually)"
note "  sleeping 5.3 s..."
sleep 5.3
lookup 198.51.100.10
lookup 8.8.8.8
note "  primary inventory:"
dump_routes '/routes?neighbor=primary'

section "5. Primary reconnects; re-advertising replaces a stale route at once"
api POST /neighbors/primary/reconnect | jq -c '{name,connected,session_id}'
P2=$(session_of primary)
note "  new primary session=$P2"
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P2,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P2,\"prefix\":\"198.51.100.0/24\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P2,\"prefix\":\"0.0.0.0/0\",\"next_hop\":\"192.0.2.1\"}" >/dev/null
note "  flap again and immediately re-advertise only the /24 in the next session:"
api POST /neighbors/primary/disconnect >/dev/null
api POST /neighbors/primary/reconnect >/dev/null
P3=$(session_of primary)
api POST /neighbors/primary/advertise \
  "{\"session_id\":$P3,\"prefix\":\"203.0.113.0/24\",\"next_hop\":\"192.0.2.1\"}" \
  | jq -c '{prefix,confirmed,replaced_stale_route}'
lookup 203.0.113.10
note "  the not-yet-repeated routes stay stale:"
lookup 198.51.100.10

section "6. A second flap must not extend the unrepeated routes' deadline"
note "  wait 2 s, then disconnect again — the /24 restarts its 5 s window,"
note "  while 198.51.100.0/24 and 0.0.0.0/0 keep the deadline from step 5:"
sleep 2.0
api POST /neighbors/primary/disconnect | jq -c '{newly_stale_routes}'
api GET '/routes?neighbor=primary' | jq -r '.routes[] | "    \(.prefix) stale for \(.expires_in_seconds)s more"'

section "7. End-of-RIB from the current session clears leftovers"
api POST /neighbors/primary/reconnect >/dev/null
P4=$(session_of primary)
note "  old session $P3 rejected:"
api POST /neighbors/primary/end-of-rib "{\"session_id\":$P3}" | jq -c '{error,detail}'
note "  current session $P4 accepted:"
api POST /neighbors/primary/end-of-rib "{\"session_id\":$P4}" | jq -c '{cleared_count,cleared_prefixes}'
lookup 198.51.100.10
lookup 203.0.113.10

section "Done"
