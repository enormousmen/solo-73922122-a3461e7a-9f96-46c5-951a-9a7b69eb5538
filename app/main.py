"""FastAPI wrapper around the drill routing table.

Endpoints (see README for the full walkthrough):

* ``POST /neighbors/{name}/disconnect`` / ``reconnect``
* ``POST /neighbors/{name}/advertise`` and ``/end-of-rib`` (current session only)
* ``PUT  /next-hops/{next_hop}``
* ``GET  /route?destination=...``

Session ids are allocated by a durable store (``SESSION_STATE_FILE``,
default ``data/session-state.json``) so a restart on the same data volume
never re-issues an id a neighbor has already used.  If the stored state
cannot be trusted or no new id can be persisted, startup aborts.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from typing import AsyncIterator, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import __version__
from .routing import DEFAULT_NEIGHBORS, RoutingTable, DrillError, parse_ipv4
from .sessions import SessionAllocationError, SessionStore

NeighborName = Literal["primary", "backup"]


class AdvertiseRequest(BaseModel):
    session_id: int = Field(..., description="Session id of the sender")
    prefix: str = Field(..., examples=["203.0.113.0/24"])
    next_hop: str = Field(..., examples=["192.0.2.1"])


class EndOfRibRequest(BaseModel):
    session_id: int


class NextHopRequest(BaseModel):
    reachable: bool


def create_app(table: RoutingTable | None = None, *, sweeper: bool = True) -> FastAPI:
    routing = table or RoutingTable(
        stale_seconds=_stale_seconds_from_env(),
        session_store=_session_store_from_env(),
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task | None = None
        if sweeper:
            task = asyncio.create_task(_sweep(routing))
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(
        title="BGP restart drill",
        version=__version__,
        description=(
            "Local BGP neighbor-restart drill API. Simulates primary/backup "
            "neighbors advertising IPv4 routes with a bounded stale window."
        ),
        lifespan=lifespan,
    )
    app.state.routing = routing

    @app.exception_handler(DrillError)
    async def drill_error_handler(request: Request, exc: DrillError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc), "error": type(exc).__name__},
        )

    @app.exception_handler(SessionAllocationError)
    async def allocation_error_handler(
        request: Request, exc: SessionAllocationError
    ) -> JSONResponse:
        # No new session id could be issued: the request fails, but the
        # current session and drill data keep their original behaviour.
        return JSONResponse(
            status_code=500,
            content={"detail": str(exc), "error": type(exc).__name__},
        )

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__}

    # -- observation --------------------------------------------------

    @app.get("/neighbors")
    def list_neighbors() -> dict:
        return {"neighbors": routing.neighbors_snapshot()}

    @app.get("/neighbors/{name}")
    def get_neighbor(name: NeighborName) -> dict:
        return routing.neighbor_detail(name)

    @app.get("/routes")
    def list_routes(neighbor: NeighborName | None = None) -> dict:
        return {"routes": routing.routes_snapshot(neighbor)}

    @app.get("/next-hops")
    def list_next_hops() -> dict:
        return {"next_hops": routing.next_hops_snapshot()}

    @app.get("/route")
    def lookup(destination: str) -> dict:
        return routing.lookup(destination)

    # -- neighbor lifecycle -------------------------------------------

    @app.post("/neighbors/{name}/disconnect")
    def disconnect(name: NeighborName) -> dict:
        return routing.disconnect(name)

    @app.post("/neighbors/{name}/reconnect")
    def reconnect(name: NeighborName) -> dict:
        return routing.reconnect(name)

    # -- BGP messages -------------------------------------------------

    @app.post("/neighbors/{name}/advertise")
    def advertise(name: NeighborName, body: AdvertiseRequest) -> dict:
        return routing.advertise(
            name, body.session_id, body.prefix, body.next_hop
        )

    @app.post("/neighbors/{name}/end-of-rib")
    def end_of_rib(name: NeighborName, body: EndOfRibRequest) -> dict:
        return routing.end_of_rib(name, body.session_id)

    # -- next-hop control ---------------------------------------------

    @app.put("/next-hops/{next_hop}")
    def set_next_hop(next_hop: str, body: NextHopRequest) -> dict:
        parse_ipv4(next_hop)  # surface a clean 422 instead of an awkward path match
        return routing.set_next_hop(next_hop, body.reachable)

    # -- drill convenience --------------------------------------------

    @app.post("/reset")
    def reset() -> dict:
        return routing.reset()

    return app


def _stale_seconds_from_env() -> float:
    raw = os.getenv("STALE_SECONDS")
    if raw is None:
        return 5.0
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(f"STALE_SECONDS must be a number, got {raw!r}") from None
    if value <= 0:
        raise RuntimeError("STALE_SECONDS must be positive")
    return value


def _session_store_from_env() -> SessionStore:
    """Open the durable session-id store.

    Raises ``SessionStoreError`` if the existing state cannot be trusted
    and ``SessionAllocationError`` if the first ids cannot be persisted —
    either way the service must not start.
    """
    raw = os.getenv("SESSION_STATE_FILE")
    path = raw if raw else os.path.join("data", "session-state.json")
    return SessionStore.load(path, DEFAULT_NEIGHBORS)


async def _sweep(table: RoutingTable, interval: float = 0.2) -> None:
    while True:
        await asyncio.sleep(interval)
        table.purge()


app = create_app()
