"""In-memory IPv4 routing table implementing the BGP restart-drill semantics.

Model
-----
Two neighbors ("primary" and "backup") advertise IPv4 prefixes with a
next hop.  A neighbor has a *session id* which changes every time it
reconnects; only advertisements and end-of-RIB markers carrying the
current session id are accepted.  Session ids come from a
``SessionStore`` (see ``app.sessions``): with the durable store used by
the service, an id is never re-issued — even after a restart or
container rebuild on the same data volume — so late messages from a
previous run cannot affect the new round.

When a neighbor disconnects its confirmed routes become *stale* and are
retained for at most ``STALE_SECONDS`` (5 s by default).  A stale route
that is re-advertised in the new session is replaced immediately and
becomes confirmed again.  A route that was *not* re-advertised keeps its
original expiry across further flaps (it is never extended).  End-of-RIB
removes whatever stale routes remain for that neighbor.

Lookup filters out routes whose next hop is currently unreachable, picks
the longest matching prefix, and breaks ties on the same prefix by
preferring a confirmed route over a stale one, then primary over backup.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Network, ip_address, ip_network
from typing import Callable, Iterable

from .sessions import SessionStore

PRIMARY = "primary"
BACKUP = "backup"
NEIGHBOR_ORDER = {PRIMARY: 0, BACKUP: 1}
DEFAULT_NEIGHBORS = (PRIMARY, BACKUP)
STALE_SECONDS = 5.0


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class DrillError(Exception):
    """Base class for errors that map onto HTTP responses."""

    status_code = 400


class NeighborNotFound(DrillError):
    status_code = 404


class InvalidRoute(DrillError):
    status_code = 422


class SessionError(DrillError):
    status_code = 409


class NeighborNotConnected(SessionError):
    """The neighbor's session is down; nothing it sends is accepted."""


class SessionMismatch(SessionError):
    """The message belongs to an old session (e.g. sent after a restart)."""


class NeighborAlreadyConnected(SessionError):
    pass


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def parse_prefix(value: str) -> IPv4Network:
    try:
        network = ip_network(value, strict=False)
    except ValueError as exc:
        raise InvalidRoute(f"invalid IPv4 prefix: {value!r}") from exc
    if network.version != 4:
        raise InvalidRoute(f"only IPv4 prefixes are supported: {value!r}")
    return network


def parse_ipv4(value: str) -> IPv4Address:
    try:
        address = ip_address(value)
    except ValueError as exc:
        raise InvalidRoute(f"invalid IPv4 address: {value!r}") from exc
    if address.version != 4:
        raise InvalidRoute(f"only IPv4 addresses are supported: {value!r}")
    return address


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass
class Route:
    prefix: IPv4Network
    next_hop: IPv4Address
    neighbor: str
    confirmed: bool = True
    stale_deadline: float | None = None

    def expires_in(self, now: float) -> float | None:
        if self.confirmed or self.stale_deadline is None:
            return None
        return max(0.0, self.stale_deadline - now)

    def as_dict(self, now: float) -> dict:
        return {
            "prefix": str(self.prefix),
            "next_hop": str(self.next_hop),
            "neighbor": self.neighbor,
            "confirmed": self.confirmed,
            "stale": not self.confirmed,
            "expires_in_seconds": _round(self.expires_in(now)),
        }


@dataclass
class Neighbor:
    name: str
    connected: bool = True
    session_id: int = 1
    routes: dict[IPv4Network, Route] | None = None

    def __post_init__(self) -> None:
        if self.routes is None:
            self.routes = {}

    def as_dict(self) -> dict:
        stale = sum(1 for route in self.routes.values() if not route.confirmed)
        return {
            "name": self.name,
            "connected": self.connected,
            "session_id": self.session_id,
            "route_count": len(self.routes),
            "stale_route_count": stale,
        }


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


# ---------------------------------------------------------------------------
# Routing table
# ---------------------------------------------------------------------------


class RoutingTable:
    """Thread-safe in-memory routing table for the drill."""

    def __init__(
        self,
        *,
        stale_seconds: float = STALE_SECONDS,
        now: Callable[[], float] = time.monotonic,
        neighbors: Iterable[str] = DEFAULT_NEIGHBORS,
        session_store: SessionStore | None = None,
    ) -> None:
        if stale_seconds <= 0:
            raise ValueError("stale_seconds must be positive")
        names = tuple(neighbors)
        if set(names) != {PRIMARY, BACKUP}:
            raise ValueError(f"neighbors must be exactly {PRIMARY!r} and {BACKUP!r}")
        self.stale_seconds = float(stale_seconds)
        self._now = now
        self._lock = threading.RLock()
        self._session_store = session_store or SessionStore.in_memory(names)
        # Each neighbor starts connected with a freshly issued session id.
        # With a durable store this is where a restart picks up a never-used
        # id; if no id can be issued the constructor raises and the service
        # must not start.
        self._neighbors: dict[str, Neighbor] = {}
        for name in names:
            session_id = self._session_store.allocate(name)
            self._neighbors[name] = Neighbor(name=name, session_id=session_id)
        # Next hops are independently togglable; unknown ones default to up.
        self._next_hops: dict[IPv4Address, bool] = {}

    # -- internal helpers ---------------------------------------------------

    def _neighbor(self, name: str) -> Neighbor:
        try:
            return self._neighbors[name]
        except KeyError:
            raise NeighborNotFound(f"unknown neighbor: {name!r}") from None

    def _purge(self, now: float) -> int:
        """Remove stale routes whose deadline has passed.  Caller holds lock."""
        removed = 0
        for neighbor in self._neighbors.values():
            for prefix, route in list(neighbor.routes.items()):
                if (
                    not route.confirmed
                    and route.stale_deadline is not None
                    and now >= route.stale_deadline
                ):
                    del neighbor.routes[prefix]
                    removed += 1
        return removed

    def _require_session(self, neighbor: Neighbor, session_id: int) -> None:
        if not neighbor.connected:
            raise NeighborNotConnected(
                f"neighbor {neighbor.name!r} is disconnected; "
                "advertisements are only accepted after reconnect"
            )
        if session_id != neighbor.session_id:
            raise SessionMismatch(
                f"session {session_id} is not the current session "
                f"({neighbor.session_id}) of neighbor {neighbor.name!r}"
            )

    def _reachable(self, next_hop: IPv4Address) -> bool:
        return self._next_hops.get(next_hop, True)

    # -- maintenance --------------------------------------------------------

    def purge(self) -> int:
        """Remove expired stale routes now (also called by the background sweeper)."""
        now = self._now()
        with self._lock:
            return self._purge(now)

    # -- observation --------------------------------------------------------

    def neighbors_snapshot(self) -> list[dict]:
        with self._lock:
            self._purge(self._now())
            return [self._neighbors[name].as_dict() for name in self._neighbors]

    def neighbor_detail(self, name: str) -> dict:
        with self._lock:
            self._purge(self._now())
            neighbor = self._neighbor(name)
            detail = neighbor.as_dict()
            detail["routes"] = self._routes_locked(neighbor)
            return detail

    def routes_snapshot(self, neighbor: str | None = None) -> list[dict]:
        with self._lock:
            now = self._now()
            self._purge(now)
            if neighbor is not None:
                selected = [self._neighbor(neighbor)]
            else:
                selected = [self._neighbors[name] for name in self._neighbors]
            routes = [
                route.as_dict(now)
                for item in selected
                for route in item.routes.values()
            ]
        routes.sort(key=lambda item: (item["prefix"], item["neighbor"]))
        return routes

    def next_hops_snapshot(self) -> list[dict]:
        with self._lock:
            now = self._now()
            self._purge(now)
            counts: dict[IPv4Address, int] = {}
            for neighbor in self._neighbors.values():
                for route in neighbor.routes.values():
                    counts[route.next_hop] = counts.get(route.next_hop, 0) + 1
            result = [
                {
                    "next_hop": str(next_hop),
                    "reachable": reachable,
                    "routes_using_next_hop": counts.get(next_hop, 0),
                }
                for next_hop, reachable in sorted(
                    self._next_hops.items(), key=lambda item: item[0]
                )
            ]
        return result

    # -- neighbor lifecycle -------------------------------------------------

    def disconnect(self, name: str) -> dict:
        """Simulate the session going down.

        Confirmed routes become stale with a deadline of now + stale_seconds.
        Routes that are already stale keep their original deadline, so a
        second flap never extends the retention of routes that were not
        re-advertised in between.
        """
        now = self._now()
        with self._lock:
            self._purge(now)
            neighbor = self._neighbor(name)
            already_down = not neighbor.connected
            newly_stale = 0
            if not already_down:
                neighbor.connected = False
                for route in neighbor.routes.values():
                    if route.confirmed:
                        route.confirmed = False
                        route.stale_deadline = now + self.stale_seconds
                        newly_stale += 1
            detail = neighbor.as_dict()
        detail["already_disconnected"] = already_down
        detail["newly_stale_routes"] = newly_stale
        return detail

    def reconnect(self, name: str) -> dict:
        """Bring the session back up and issue a new session id.

        If no new id can be issued (``SessionAllocationError``) the
        neighbor stays disconnected and its stale routes keep their
        original deadlines.
        """
        with self._lock:
            self._purge(self._now())
            neighbor = self._neighbor(name)
            if neighbor.connected:
                raise NeighborAlreadyConnected(
                    f"neighbor {name!r} is already connected (session {neighbor.session_id})"
                )
            new_session = self._session_store.allocate(name)
            neighbor.connected = True
            neighbor.session_id = new_session
            return neighbor.as_dict()

    # -- BGP messages -------------------------------------------------------

    def advertise(
        self, name: str, session_id: int, prefix: str, next_hop: str
    ) -> dict:
        """Accept an advertisement from the current session.

        Re-advertising a stale prefix replaces the old route immediately and
        marks it confirmed again.
        """
        network = parse_prefix(prefix)
        address = parse_ipv4(next_hop)
        with self._lock:
            now = self._now()
            self._purge(now)
            neighbor = self._neighbor(name)
            self._require_session(neighbor, session_id)
            previous = neighbor.routes.get(network)
            replaced_stale = previous is not None and not previous.confirmed
            route = Route(
                prefix=network,
                next_hop=address,
                neighbor=name,
                confirmed=True,
                stale_deadline=None,
            )
            neighbor.routes[network] = route
            self._next_hops.setdefault(address, True)
            return {
                "neighbor": name,
                "session_id": session_id,
                **route.as_dict(now),
                "replaced_stale_route": replaced_stale,
            }

    def end_of_rib(self, name: str, session_id: int) -> dict:
        """Accept an end-of-RIB marker from the current session.

        Any stale route of this neighbor that was not refreshed is removed.
        """
        with self._lock:
            self._purge(self._now())
            neighbor = self._neighbor(name)
            self._require_session(neighbor, session_id)
            stale_prefixes = sorted(
                str(prefix)
                for prefix, route in neighbor.routes.items()
                if not route.confirmed
            )
            for prefix in [p for p, r in neighbor.routes.items() if not r.confirmed]:
                del neighbor.routes[prefix]
            return {
                "neighbor": name,
                "session_id": session_id,
                "cleared_count": len(stale_prefixes),
                "cleared_prefixes": stale_prefixes,
            }

    # -- next-hop control ---------------------------------------------------

    def set_next_hop(self, next_hop: str, reachable: bool) -> dict:
        address = parse_ipv4(next_hop)
        with self._lock:
            now = self._now()
            self._purge(now)
            self._next_hops[address] = reachable
            using = sum(
                1
                for neighbor in self._neighbors.values()
                for route in neighbor.routes.values()
                if route.next_hop == address
            )
            return {
                "next_hop": str(address),
                "reachable": reachable,
                "routes_using_next_hop": using,
            }

    # -- lookup -------------------------------------------------------------

    def lookup(self, destination: str) -> dict:
        """Longest-prefix lookup among routes with a reachable next hop."""
        address = parse_ipv4(destination)
        now = self._now()
        with self._lock:
            self._purge(now)
            best: Route | None = None
            best_key: tuple[int, bool, int] | None = None
            longest_match: Route | None = None
            for neighbor in self._neighbors.values():
                for prefix, route in neighbor.routes.items():
                    if address not in prefix:
                        continue
                    if (
                        longest_match is None
                        or prefix.prefixlen > longest_match.prefix.prefixlen
                    ):
                        longest_match = route
                    if not self._reachable(route.next_hop):
                        continue
                    key = (
                        prefix.prefixlen,
                        route.confirmed,
                        -NEIGHBOR_ORDER[route.neighbor],
                    )
                    if best_key is None or key > best_key:
                        best_key = key
                        best = route

            if best is None:
                if longest_match is None:
                    reason = "no_matching_route"
                else:
                    reason = "next_hop_unreachable"
                return {
                    "destination": str(address),
                    "reachable": False,
                    "prefix": None,
                    "next_hop": None,
                    "neighbor": None,
                    "stale": None,
                    "expires_in_seconds": None,
                    "longest_matching_prefix": (
                        None if longest_match is None else str(longest_match.prefix)
                    ),
                    "reason": reason,
                }

            result = {
                "destination": str(address),
                "reachable": True,
                **best.as_dict(now),
                "longest_matching_prefix": str(best.prefix),
            }
            result["reason"] = None
            return result

    # -- drill convenience --------------------------------------------------

    def reset(self) -> dict:
        """Clear all routes / next-hop state and re-establish both sessions.

        New session ids are issued for both neighbors first; if any id
        cannot be issued (``SessionAllocationError``) nothing is cleared
        and the current sessions and drill data keep their original
        behaviour.
        """
        with self._lock:
            new_sessions = {
                name: self._session_store.allocate(name) for name in self._neighbors
            }
            for name, neighbor in self._neighbors.items():
                neighbor.connected = True
                neighbor.session_id = new_sessions[name]
                neighbor.routes.clear()
            self._next_hops.clear()
            return {
                "reset": True,
                "neighbors": [self._neighbors[name].as_dict() for name in self._neighbors],
            }

    # -- internals ----------------------------------------------------------

    def _routes_locked(self, neighbor: Neighbor) -> list[dict]:
        now = self._now()
        routes = [route.as_dict(now) for route in neighbor.routes.values()]
        routes.sort(key=lambda item: item["prefix"])
        return routes
