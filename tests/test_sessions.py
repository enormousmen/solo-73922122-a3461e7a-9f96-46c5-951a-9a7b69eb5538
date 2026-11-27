"""Tests for durable, never-re-issued session ids across service restarts.

A "restart" is simulated by building a brand new ``RoutingTable`` (and a
brand new ``SessionStore``) over the *same* state file — exactly what
happens when the process or container is replaced while the data volume
is kept.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.routing import (
    NeighborNotConnected,
    RoutingTable,
    SessionMismatch,
)
from app.sessions import (
    MAX_SESSION_ID,
    SessionAllocationError,
    SessionStore,
    SessionStoreError,
)

NEIGHBORS = ("primary", "backup")


def fresh_table(state_file, **kwargs) -> RoutingTable:
    """A new routing table over ``state_file`` — i.e. a (re)started service."""
    kwargs.setdefault("stale_seconds", 5.0)
    kwargs["session_store"] = SessionStore.load(state_file, NEIGHBORS)
    return RoutingTable(**kwargs)


def write_state(state_file, primary: int, backup: int) -> None:
    state_file.write_text(
        json.dumps(
            {
                "version": 1,
                "last_session_id": {"primary": primary, "backup": backup},
            }
        )
    )


# ---------------------------------------------------------------------------
# Restart semantics
# ---------------------------------------------------------------------------


def test_restart_never_reuses_session_ids(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    first = fresh_table(state)
    assert first.neighbor_detail("primary")["session_id"] == 1
    first.advertise("primary", 1, "203.0.113.0/24", "192.0.2.1")
    first.disconnect("primary")
    first.reconnect("primary")  # session 2
    first.advertise("primary", 2, "203.0.113.0/24", "192.0.2.1")

    # "restart": a brand new table over the same state file
    second = fresh_table(state)
    current = second.neighbor_detail("primary")["session_id"]
    assert current == 3  # 1 and 2 belonged to the previous round

    # late messages from the previous round are fenced off
    with pytest.raises(SessionMismatch):
        second.advertise("primary", 2, "198.51.100.0/24", "192.0.2.9")
    with pytest.raises(SessionMismatch):
        second.end_of_rib("primary", 2)
    with pytest.raises(SessionMismatch):
        second.advertise("primary", 1, "198.51.100.0/24", "192.0.2.9")

    # the current session is served normally
    result = second.advertise("primary", current, "203.0.113.0/24", "192.0.2.1")
    assert result["confirmed"] is True
    assert second.lookup("203.0.113.9")["reachable"] is True


def test_ids_strictly_increase_across_many_restarts(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    seen = {"primary": set(), "backup": set()}
    previous = {"primary": 0, "backup": 0}
    for _ in range(4):
        table = fresh_table(state)
        for name in NEIGHBORS:
            session = table.neighbor_detail(name)["session_id"]
            assert session > previous[name]
            assert session not in seen[name]
            seen[name].add(session)
            previous[name] = session
        # burn one more id per neighbor via a flap
        for name in NEIGHBORS:
            table.disconnect(name)
            table.reconnect(name)


def test_reset_after_restart_continues_monotonic(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    first = fresh_table(state)
    first.reset()  # issues session 2 for both
    second = fresh_table(state)  # restart -> session 3
    assert second.neighbor_detail("primary")["session_id"] == 3
    with pytest.raises(SessionMismatch):
        second.advertise("primary", 2, "10.0.0.0/8", "192.0.2.1")


def test_state_file_records_issued_ids_atomically(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    table = fresh_table(state)
    table.disconnect("primary")
    table.reconnect("primary")
    data = json.loads(state.read_text(encoding="utf-8"))
    assert data == {
        "version": 1,
        "last_session_id": {"primary": 2, "backup": 1},
    }
    # atomic write: no temporary file is left behind
    assert not (tmp_path / "session-state.json.tmp").exists()


# ---------------------------------------------------------------------------
# Startup failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        "",
        "[]",
        "{}",
        '{"version": 1}',
        '{"version": 2, "last_session_id": {"primary": 1, "backup": 1}}',
        '{"version": 1, "last_session_id": "primary"}',
        '{"version": 1, "last_session_id": {"primary": 1}}',
        '{"version": 1, "last_session_id": {"primary": 1, "backup": 1, "extra": 1}}',
        '{"version": 1, "last_session_id": {"primary": 1.5, "backup": 1}}',
        '{"version": 1, "last_session_id": {"primary": true, "backup": 1}}',
        '{"version": 1, "last_session_id": {"primary": -1, "backup": 1}}',
        '{"version": 1, "last_session_id": {"primary": %d, "backup": 1}}'
        % (MAX_SESSION_ID + 1),
    ],
)
def test_untrustworthy_state_file_aborts_startup(tmp_path, payload) -> None:
    state = tmp_path / "session-state.json"
    state.write_text(payload)
    with pytest.raises(SessionStoreError):
        fresh_table(state)


def test_exhausted_id_space_aborts_startup(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID, backup=0)
    with pytest.raises(SessionAllocationError):
        fresh_table(state)  # startup cannot issue a fresh id for primary


def test_unwritable_state_location_aborts_startup(tmp_path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("occupied")
    # parent path is a regular file: mkdir/open must fail even as root
    with pytest.raises(SessionAllocationError):
        fresh_table(blocker / "session-state.json")


# ---------------------------------------------------------------------------
# Allocation failures at runtime: state keeps its original behaviour
# ---------------------------------------------------------------------------


def test_reconnect_failure_keeps_old_session_and_stale_rules(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID - 1, backup=0)
    table = fresh_table(state)  # primary starts at MAX_SESSION_ID
    assert table.neighbor_detail("primary")["session_id"] == MAX_SESSION_ID
    table.advertise("primary", MAX_SESSION_ID, "203.0.113.0/24", "192.0.2.1")
    table.disconnect("primary")

    with pytest.raises(SessionAllocationError):
        table.reconnect("primary")

    # nothing changed: still down, same session, stale route intact
    detail = table.neighbor_detail("primary")
    assert detail["connected"] is False
    assert detail["session_id"] == MAX_SESSION_ID
    assert detail["stale_route_count"] == 1
    # the stale route is still usable under the original rules
    lookup = table.lookup("203.0.113.9")
    assert lookup["reachable"] is True
    assert lookup["stale"] is True
    # and the disconnected session is still fenced
    with pytest.raises(NeighborNotConnected):
        table.advertise("primary", MAX_SESSION_ID, "203.0.113.0/24", "192.0.2.1")


def test_reset_failure_keeps_routes_sessions_and_next_hops(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID - 1, backup=MAX_SESSION_ID - 1)
    table = fresh_table(state)  # both neighbors start at MAX_SESSION_ID
    table.advertise("primary", MAX_SESSION_ID, "203.0.113.0/24", "192.0.2.1")
    table.set_next_hop("192.0.2.1", False)

    with pytest.raises(SessionAllocationError):
        table.reset()

    # nothing was cleared or renumbered
    detail = table.neighbor_detail("primary")
    assert detail["session_id"] == MAX_SESSION_ID
    assert detail["route_count"] == 1
    assert table.lookup("203.0.113.9")["reason"] == "next_hop_unreachable"


def test_persist_failure_on_reconnect_issues_nothing(tmp_path, monkeypatch) -> None:
    state = tmp_path / "session-state.json"
    store = SessionStore.load(state, NEIGHBORS)
    table = RoutingTable(stale_seconds=5.0, session_store=store)
    table.disconnect("primary")

    def boom(*args, **kwargs) -> None:
        raise OSError("disk full")

    # fail the atomic rename inside the real _persist (which wraps OSError)
    monkeypatch.setattr("app.sessions.os.replace", boom)
    with pytest.raises(SessionAllocationError):
        table.reconnect("primary")

    # the id was not committed anywhere: neighbor unchanged, store unchanged
    detail = table.neighbor_detail("primary")
    assert detail["connected"] is False
    assert detail["session_id"] == 1
    assert store.last_issued("primary") == 1


# ---------------------------------------------------------------------------
# JSON integer precision
# ---------------------------------------------------------------------------


def test_session_ids_stay_exact_json_integers(tmp_path) -> None:
    assert MAX_SESSION_ID == 2**53 - 1 == 9007199254740991
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID - 1, backup=0)
    table = fresh_table(state)
    session = table.neighbor_detail("primary")["session_id"]
    assert session == MAX_SESSION_ID
    assert type(session) is int
    # exactly representable as an IEEE-754 double: every JSON client,
    # including JavaScript, reads it precisely
    assert int(float(session)) == session


def test_in_memory_store_keeps_legacy_behaviour() -> None:
    table = RoutingTable(stale_seconds=5.0)
    assert table.neighbor_detail("primary")["session_id"] == 1
    table.disconnect("primary")
    assert table.reconnect("primary")["session_id"] == 2


# ---------------------------------------------------------------------------
# HTTP surface
# ---------------------------------------------------------------------------


def build_client(state_file) -> TestClient:
    table = fresh_table(state_file)
    return TestClient(create_app(table, sweeper=False))


def advertise(client: TestClient, session: int, prefix: str, next_hop: str):
    return client.post(
        "/neighbors/primary/advertise",
        json={"session_id": session, "prefix": prefix, "next_hop": next_hop},
    )


def test_api_restart_fences_old_session(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    with build_client(state) as client:
        old_session = client.get("/neighbors/primary").json()["session_id"]
        assert advertise(client, old_session, "203.0.113.0/24", "192.0.2.1").status_code == 200

    # restart the service on the same state file
    with build_client(state) as client:
        new_session = client.get("/neighbors/primary").json()["session_id"]
        assert new_session > old_session

        late = advertise(client, old_session, "198.51.100.0/24", "192.0.2.9")
        assert late.status_code == 409
        assert late.json()["error"] == "SessionMismatch"

        late_eor = client.post(
            "/neighbors/primary/end-of-rib", json={"session_id": old_session}
        )
        assert late_eor.status_code == 409
        assert late_eor.json()["error"] == "SessionMismatch"

        assert advertise(client, new_session, "203.0.113.0/24", "192.0.2.1").status_code == 200
        lookup = client.get("/route", params={"destination": "203.0.113.10"}).json()
        assert lookup["reachable"] is True
        assert lookup["next_hop"] == "192.0.2.1"


def test_api_reconnect_allocation_failure_returns_500_and_keeps_state(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID - 1, backup=0)
    with build_client(state) as client:
        assert client.post("/neighbors/primary/disconnect").status_code == 200
        response = client.post("/neighbors/primary/reconnect")
        assert response.status_code == 500
        assert response.json()["error"] == "SessionAllocationError"
        detail = client.get("/neighbors/primary").json()
        assert detail["connected"] is False
        assert detail["session_id"] == MAX_SESSION_ID


def test_api_reset_allocation_failure_returns_500_and_keeps_state(tmp_path) -> None:
    state = tmp_path / "session-state.json"
    write_state(state, primary=MAX_SESSION_ID - 1, backup=MAX_SESSION_ID - 1)
    with build_client(state) as client:
        assert advertise(client, MAX_SESSION_ID, "203.0.113.0/24", "192.0.2.1").status_code == 200
        response = client.post("/reset")
        assert response.status_code == 500
        assert response.json()["error"] == "SessionAllocationError"
        assert client.get("/routes").json()["routes"] != []
        assert client.get("/neighbors/primary").json()["session_id"] == MAX_SESSION_ID
