"""HTTP-level tests for the FastAPI drill API."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.routing import RoutingTable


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
def client(clock: Clock) -> TestClient:
    table = RoutingTable(stale_seconds=5.0, now=clock)
    app = create_app(table, sweeper=False)
    with TestClient(app) as test_client:
        yield test_client


def advertise(client: TestClient, neighbor: str, session: int, prefix: str, nh: str):
    return client.post(
        f"/neighbors/{neighbor}/advertise",
        json={"session_id": session, "prefix": prefix, "next_hop": nh},
    )


def test_health(client: TestClient) -> None:
    assert client.get("/health").json()["status"] == "ok"


def test_neighbors_start_connected(client: TestClient) -> None:
    data = client.get("/neighbors").json()["neighbors"]
    assert [n["name"] for n in data] == ["primary", "backup"]
    assert all(n["connected"] for n in data)
    assert data[0]["session_id"] == 1


def test_full_lookup_flow(client: TestClient, clock: Clock) -> None:
    assert advertise(client, "primary", 1, "203.0.113.0/24", "192.0.2.1").status_code == 200
    result = client.get("/route", params={"destination": "203.0.113.10"}).json()
    assert result["reachable"] is True
    assert result["next_hop"] == "192.0.2.1"
    assert result["stale"] is False

    client.post("/neighbors/primary/disconnect")
    stale = client.get("/route", params={"destination": "203.0.113.10"}).json()
    assert stale["reachable"] is True
    assert stale["stale"] is True
    assert 0 < stale["expires_in_seconds"] <= 5.0

    clock.advance(5.1)
    gone = client.get("/route", params={"destination": "203.0.113.10"}).json()
    assert gone["reachable"] is False
    assert gone["reason"] == "no_matching_route"


def test_old_session_rejected_with_409(client: TestClient) -> None:
    client.post("/neighbors/primary/disconnect")
    client.post("/neighbors/primary/reconnect")
    response = advertise(client, "primary", 1, "10.0.0.0/8", "192.0.2.1")
    assert response.status_code == 409
    assert response.json()["error"] == "SessionMismatch"
    eor = client.post("/neighbors/primary/end-of-rib", json={"session_id": 1})
    assert eor.status_code == 409


def test_disconnected_neighbor_rejected(client: TestClient) -> None:
    client.post("/neighbors/primary/disconnect")
    response = advertise(client, "primary", 1, "10.0.0.0/8", "192.0.2.1")
    assert response.status_code == 409
    assert response.json()["error"] == "NeighborNotConnected"


def test_next_hop_toggle(client: TestClient) -> None:
    advertise(client, "primary", 1, "203.0.113.0/24", "192.0.2.1")
    resp = client.put("/next-hops/192.0.2.1", json={"reachable": False})
    assert resp.status_code == 200
    assert resp.json()["routes_using_next_hop"] == 1
    assert client.get("/route", params={"destination": "203.0.113.10"}).json()["reachable"] is False
    client.put("/next-hops/192.0.2.1", json={"reachable": True})
    assert client.get("/route", params={"destination": "203.0.113.10"}).json()["reachable"] is True


def test_invalid_prefix_returns_422(client: TestClient) -> None:
    response = advertise(client, "primary", 1, "999.1.1.1/24", "192.0.2.1")
    assert response.status_code == 422


def test_invalid_neighbor_returns_422(client: TestClient) -> None:
    assert client.post("/neighbors/tertiary/disconnect").status_code == 422


def test_invalid_next_hop_path_returns_422(client: TestClient) -> None:
    response = client.put("/next-hops/not-an-ip", json={"reachable": False})
    assert response.status_code == 422


def test_reset(client: TestClient) -> None:
    advertise(client, "primary", 1, "203.0.113.0/24", "192.0.2.1")
    client.post("/reset")
    assert client.get("/routes").json()["routes"] == []


def test_expired_stale_routes_do_not_show_in_inventory(client: TestClient, clock: Clock) -> None:
    advertise(client, "primary", 1, "203.0.113.0/24", "192.0.2.1")
    client.post("/neighbors/primary/disconnect")
    clock.advance(5.1)
    assert client.get("/routes").json()["routes"] == []
    assert client.get("/neighbors/primary").json()["route_count"] == 0
    # even the summary endpoint must not report the expired route
    assert client.get("/neighbors").json()["neighbors"][0]["route_count"] == 0
