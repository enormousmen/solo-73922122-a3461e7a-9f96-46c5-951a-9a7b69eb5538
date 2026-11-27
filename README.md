# BGP restart drill — local neighbor-restart routing API

A small FastAPI service used on the duty desk to rehearse main/backup BGP
neighbor restarts against simulated IPv4 advertisements, and to see which
prefixes remain reachable while the primary neighbor is down.

## Behaviour implemented

* Two neighbors, `primary` and `backup`, each with an independent IPv4
  routing table (prefix → next hop).
* A neighbor can be disconnected and reconnected. Each reconnect issues a
  **new session id**; advertisements and end-of-RIB markers are accepted
  **only from the current session** of a connected neighbor. Old-session or
  disconnected-session messages get `409`.
* When a neighbor disconnects its routes become **stale** and are retained for
  **at most 5 seconds** (`STALE_SECONDS`, default 5). A stale route expires on
  its own deadline.
* A route that is **not** re-advertised keeps its original deadline across a
  further disconnect — a second flap never extends it. A re-advertised prefix
  **replaces** the old route immediately and is confirmed again.
* **End-of-RIB** (from the current session) clears the remaining stale routes
  for that neighbor.
* Each next hop can be toggled reachable/unreachable independently of
  neighbor state.
* Lookup for a destination IP: consider only routes whose next hop is
  reachable, take the **longest matching prefix**, and break same-prefix ties
  by **confirmed before stale**, then **primary before backup**. The response
  reports next hop, neighbor, prefix, and stale state (with remaining seconds).
  No match → `reachable: false` with a reason
  (`no_matching_route` or `next_hop_unreachable`).

## Run with Docker Compose

```bash
docker compose up --build -d
curl -s localhost:8000/health           # {"status":"ok",...}
./demo.sh                               # guided disconnect/reconnect walkthrough
```

API docs: <http://localhost:8000/docs>. Stop with `docker compose down`.

## Run without Docker

```bash
python3 -m pip install -r requirements.txt pytest httpx
uvicorn app.main:app --host 127.0.0.1 --port 8000
./demo.sh
python3 -m pytest
```

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/health` | liveness |
| GET | `/neighbors` | summary of both neighbors (session, counts) |
| GET | `/neighbors/{name}` | one neighbor plus its routes |
| GET | `/routes?neighbor=` | route inventory (all or one neighbor) |
| GET | `/next-hops` | next-hop reachability and usage counts |
| GET | `/route?destination=IP` | longest-prefix lookup |
| POST | `/neighbors/{name}/disconnect` | session down; routes go stale (≤5 s) |
| POST | `/neighbors/{name}/reconnect` | session up with a new session id |
| POST | `/neighbors/{name}/advertise` | `{session_id, prefix, next_hop}` |
| POST | `/neighbors/{name}/end-of-rib` | `{session_id}` — clears remaining stale routes |
| PUT | `/next-hops/{ip}` | `{reachable: bool}` |
| POST | `/reset` | clear routes and next-hop state, reconnect both |

`{name}` is `primary` or `backup`. Errors carry `{"detail": "...", "error": "ClassName"}`
with `404` (unknown neighbor), `409` (session/connection problems), or `422`
(bad input).

## Worked example: what changes during a primary restart

Starting state — both neighbors advertise `203.0.113.0/24`; primary also
advertises `198.51.100.0/24` and a default route:

```
203.0.113.10 -> 192.0.2.1  via primary 203.0.113.0/24  [confirmed]
198.51.100.10 -> 192.0.2.1 via primary 198.51.100.0/24 [confirmed]
8.8.8.8      -> 192.0.2.1  via primary 0.0.0.0/0       [confirmed]
```

After `POST /neighbors/primary/disconnect` (primary routes stale for 5 s):

```
203.0.113.10 -> 198.51.100.1 via backup 203.0.113.0/24  [confirmed]   # confirmed backup wins
198.51.100.10 -> 192.0.2.1   via primary 198.51.100.0/24 [STALE, ~4.9s left]
8.8.8.8      -> 192.0.2.1    via primary 0.0.0.0/0      [STALE, ~4.9s left]
```

With primary's next hop `192.0.2.1` set unreachable, the stale primary routes
are filtered out and `198.51.100.10` reports `UNREACHABLE (next_hop_unreachable)`,
while `203.0.113.10` still resolves via backup.

After >5 s the stale routes expire; `198.51.100.10` becomes `UNREACHABLE
(no_matching_route)`. When primary reconnects (new session) and re-advertises
only `203.0.113.0/24`, that route is confirmed and preferred immediately,
the unrefreshed routes stay stale on their original deadline, and a current-
session end-of-RIB removes whatever remains. `./demo.sh` prints this whole
sequence, including the second-flap deadline check.

## Tests

`python3 -m pytest` — engine tests use a fake clock to assert exact expiry,
tie-breaking, session fencing and non-extension; API tests exercise the HTTP
surface and status codes.

## Layout

```
app/routing.py   routing table, stale/session semantics, lookup
app/main.py      FastAPI app and endpoints
tests/           engine + HTTP tests
demo.sh          guided disconnect/reconnect walkthrough
Dockerfile, docker-compose.yml, requirements.txt
```
