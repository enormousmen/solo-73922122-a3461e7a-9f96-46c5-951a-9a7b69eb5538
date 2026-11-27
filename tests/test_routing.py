"""Unit tests for the routing engine, using a controllable fake clock."""

from __future__ import annotations

import pytest

from app.routing import (
    NeighborAlreadyConnected,
    NeighborNotConnected,
    SessionMismatch,
    RoutingTable,
)


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def table(clock: Clock) -> RoutingTable:
    tbl = RoutingTable(stale_seconds=5.0, now=clock)
    tbl.advertise("primary", 1, "203.0.113.0/24", "192.0.2.1")
    return tbl


def test_longest_prefix_wins(table: RoutingTable) -> None:
    table.advertise("backup", 1, "203.0.113.128/25", "198.51.100.1")
    result = table.lookup("203.0.113.200")
    assert result["reachable"] is True
    assert result["prefix"] == "203.0.113.128/25"
    assert result["next_hop"] == "198.51.100.1"
    assert result["neighbor"] == "backup"
    assert result["stale"] is False


def test_no_match_reports_unreachable(table: RoutingTable) -> None:
    result = table.lookup("10.0.0.1")
    assert result["reachable"] is False
    assert result["reason"] == "no_matching_route"
    assert result["next_hop"] is None


def test_same_prefix_primary_beats_backup(table: RoutingTable) -> None:
    table.advertise("backup", 1, "203.0.113.0/24", "198.51.100.1")
    result = table.lookup("203.0.113.9")
    assert result["neighbor"] == "primary"
    assert result["next_hop"] == "192.0.2.1"


def test_confirmed_beats_stale_for_same_prefix(table: RoutingTable, clock: Clock) -> None:
    table.advertise("backup", 1, "203.0.113.0/24", "198.51.100.1")
    table.disconnect("primary")
    result = table.lookup("203.0.113.9")
    assert result["neighbor"] == "backup"
    assert result["stale"] is False


def test_stale_route_still_selected_if_only_option(table: RoutingTable, clock: Clock) -> None:
    table.disconnect("primary")
    result = table.lookup("203.0.113.9")
    assert result["reachable"] is True
    assert result["neighbor"] == "primary"
    assert result["stale"] is True
    assert result["expires_in_seconds"] == pytest.approx(5.0)


def test_stale_expires_after_five_seconds(table: RoutingTable, clock: Clock) -> None:
    table.disconnect("primary")
    clock.advance(4.9)
    assert table.lookup("203.0.113.9")["reachable"] is True
    clock.advance(0.2)
    result = table.lookup("203.0.113.9")
    assert result["reachable"] is False
    assert result["reason"] == "no_matching_route"


def test_reconnect_advertising_replaces_stale_immediately(
    table: RoutingTable, clock: Clock
) -> None:
    table.disconnect("primary")
    clock.advance(1.0)
    new = table.reconnect("primary")
    assert new["session_id"] == 2
    result = table.advertise("primary", 2, "203.0.113.0/24", "192.0.2.1")
    assert result["replaced_stale_route"] is True
    assert result["confirmed"] is True
    lookup = table.lookup("203.0.113.9")
    assert lookup["stale"] is False
    assert lookup["expires_in_seconds"] is None


def test_second_disconnect_does_not_extend_unrefreshed_route(
    table: RoutingTable, clock: Clock
) -> None:
    table.disconnect("primary")           # stale until t=1005
    clock.advance(2.0)                    # t=1002
    table.reconnect("primary")
    table.advertise("primary", 2, "203.0.113.0/24", "192.0.2.1")  # refreshed
    other = table.advertise("primary", 2, "198.18.0.0/15", "192.0.2.1")
    assert other["prefix"] == "198.18.0.0/15"

    # second flap at t=1002: both become stale until t=1007
    table.disconnect("primary")
    clock.advance(1.0)
    table.reconnect("primary")
    # re-advertise only the /24; the /15 must keep the t=1007 deadline
    table.advertise("primary", 3, "203.0.113.0/24", "192.0.2.1")
    third = table.disconnect("primary")   # at t=1003, does not flush anything
    assert third["newly_stale_routes"] == 1  # only the refreshed /24 became stale
    clock.advance(4.0)                    # t=1007: /15 deadline reached
    routes = {r["prefix"]: r for r in table.routes_snapshot("primary")}
    assert "198.18.0.0/15" not in routes
    assert "203.0.113.0/24" in routes     # its deadline is t=1008
    assert routes["203.0.113.0/24"]["expires_in_seconds"] == pytest.approx(1.0)


def test_second_disconnect_route_unrefreshed_keeps_original_deadline(
    table: RoutingTable, clock: Clock
) -> None:
    table.disconnect("primary")           # /24 stale until t=1005
    clock.advance(1.0)
    table.reconnect("primary")            # connects, does not advertise yet
    # second flap at t=1001; the /24 was never re-advertised -> deadline stays 1005
    info = table.disconnect("primary")
    assert info["newly_stale_routes"] == 0
    clock.advance(4.0)                    # t=1005
    assert table.lookup("203.0.113.9")["reachable"] is False


def test_end_of_rib_clears_remaining_stale(table: RoutingTable, clock: Clock) -> None:
    table.advertise("primary", 1, "198.18.0.0/15", "192.0.2.1")
    table.disconnect("primary")
    table.reconnect("primary")
    table.advertise("primary", 2, "203.0.113.0/24", "192.0.2.1")  # refreshed
    result = table.end_of_rib("primary", 2)
    assert result["cleared_prefixes"] == ["198.18.0.0/15"]
    assert len(table.routes_snapshot("primary")) == 1


def test_old_session_advertisement_rejected(table: RoutingTable) -> None:
    table.disconnect("primary")
    table.reconnect("primary")            # session 2
    with pytest.raises(SessionMismatch):
        table.advertise("primary", 1, "10.0.0.0/8", "192.0.2.1")
    with pytest.raises(SessionMismatch):
        table.end_of_rib("primary", 1)


def test_advertisement_rejected_while_disconnected(table: RoutingTable) -> None:
    table.disconnect("primary")
    with pytest.raises(NeighborNotConnected):
        table.advertise("primary", 1, "10.0.0.0/8", "192.0.2.1")
    with pytest.raises(NeighborNotConnected):
        table.end_of_rib("primary", 1)


def test_reconnect_twice_rejected(table: RoutingTable) -> None:
    with pytest.raises(NeighborAlreadyConnected):
        table.reconnect("primary")


def test_unreachable_next_hop_excluded(table: RoutingTable) -> None:
    table.set_next_hop("192.0.2.1", False)
    result = table.lookup("203.0.113.9")
    assert result["reachable"] is False
    assert result["reason"] == "next_hop_unreachable"
    assert result["longest_matching_prefix"] == "203.0.113.0/24"

    table.set_next_hop("192.0.2.1", True)
    assert table.lookup("203.0.113.9")["reachable"] is True


def test_unreachable_primary_falls_back_to_backup(table: RoutingTable) -> None:
    table.advertise("backup", 1, "203.0.113.0/24", "198.51.100.1")
    table.set_next_hop("192.0.2.1", False)
    result = table.lookup("203.0.113.9")
    assert result["neighbor"] == "backup"


def test_backup_route_does_not_survive_primary_unreachable_if_same_next_hop(
    table: RoutingTable,
) -> None:
    table.advertise("backup", 1, "203.0.113.0/24", "192.0.2.1")
    table.set_next_hop("192.0.2.1", False)
    assert table.lookup("203.0.113.9")["reachable"] is False


def test_reset_clears_state(table: RoutingTable) -> None:
    table.disconnect("primary")
    table.reset()
    assert table.routes_snapshot() == []
    assert table.neighbors_snapshot()[0]["connected"] is True
