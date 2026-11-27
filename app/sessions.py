"""Durable, monotonically increasing session-id allocation.

A neighbor's session id must never be re-issued once it has been used —
not even after the service restarts or the container is rebuilt — as long
as the data volume is kept.  Otherwise a late advertisement or end-of-RIB
marker from before the restart could be mistaken for the new session and
modify or clear the new round's routes.

The store records the last session id issued to each neighbor in a JSON
state file; the next id is always ``last + 1``.  The file is written
atomically (temporary file + ``os.replace`` + fsync) so a crash cannot
leave a half-written state behind.

Session ids stay plain JSON integers that any client can read precisely,
so they are capped at 2**53 - 1 (the largest integer exactly
representable in IEEE-754 double precision — JavaScript's
``Number.MAX_SAFE_INTEGER``).  When no further id can be issued, or the
state cannot be persisted, allocation fails loudly:

* at startup the error aborts the boot (the service must not start);
* at reconnect/reset the error is returned to the caller and the previous
  session and drill data keep their original behaviour.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Iterable

#: Largest session id: the biggest integer a JSON client reads precisely.
MAX_SESSION_ID = 2**53 - 1

#: Version of the on-disk state format.
STATE_VERSION = 1


class SessionStoreError(Exception):
    """The persisted session state cannot be trusted; startup must abort."""


class SessionAllocationError(Exception):
    """A new session id could not be issued (id space exhausted or the
    state file could not be persisted).  Nothing was issued."""


class SessionStore:
    """Issues per-neighbor session ids, optionally persisted to disk.

    Use :meth:`load` for the durable store backed by a state file and
    :meth:`in_memory` for a volatile store with identical allocation
    rules (used by the unit tests).
    """

    def __init__(
        self,
        path: Path | None,
        neighbors: tuple[str, ...],
        last_issued: dict[str, int],
    ) -> None:
        self._path = path
        self._neighbors = neighbors
        self._last_issued = dict(last_issued)
        self._lock = threading.Lock()

    # -- constructors ----------------------------------------------------

    @classmethod
    def in_memory(cls, neighbors: Iterable[str]) -> "SessionStore":
        """Volatile store: same allocation rules, nothing persisted."""
        names = tuple(neighbors)
        return cls(None, names, {name: 0 for name in names})

    @classmethod
    def load(cls, path: str | Path, neighbors: Iterable[str]) -> "SessionStore":
        """Open the durable store backed by ``path``.

        A missing file means nothing has been issued yet (fresh volume).
        An existing file that cannot be read, parsed, or trusted raises
        :class:`SessionStoreError` — the caller must abort startup rather
        than risk re-issuing a session id.
        """
        names = tuple(neighbors)
        state_path = Path(path)
        if not state_path.exists():
            return cls(state_path, names, {name: 0 for name in names})
        try:
            raw = state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SessionStoreError(
                f"cannot read session state file {state_path}: {exc}"
            ) from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise SessionStoreError(
                f"session state file {state_path} is not valid JSON: {exc}"
            ) from exc
        last_issued = cls._validate(state_path, data, names)
        return cls(state_path, names, last_issued)

    @staticmethod
    def _validate(
        path: Path, data: object, names: tuple[str, ...]
    ) -> dict[str, int]:
        def fail(reason: str) -> SessionStoreError:
            return SessionStoreError(
                f"session state file {path} is not trustworthy: {reason}"
            )

        if not isinstance(data, dict):
            raise fail("top level must be a JSON object")
        if data.get("version") != STATE_VERSION:
            raise fail(
                f"unsupported version {data.get('version')!r} "
                f"(expected {STATE_VERSION})"
            )
        raw_ids = data.get("last_session_id")
        if not isinstance(raw_ids, dict):
            raise fail("missing object 'last_session_id'")
        expected = set(names)
        unknown = sorted(set(raw_ids) - expected)
        missing = sorted(expected - set(raw_ids))
        if unknown:
            raise fail(f"state lists unknown neighbors: {', '.join(unknown)}")
        if missing:
            raise fail(f"state is missing neighbors: {', '.join(missing)}")
        last_issued: dict[str, int] = {}
        for name in names:
            value = raw_ids[name]
            # type() instead of isinstance(): bool is an int subclass.
            if type(value) is not int:
                raise fail(f"session id of {name!r} is not an integer: {value!r}")
            if not 0 <= value <= MAX_SESSION_ID:
                raise fail(f"session id of {name!r} is out of range: {value}")
            last_issued[name] = value
        return last_issued

    # -- inspection ------------------------------------------------------

    @property
    def path(self) -> Path | None:
        """The state file this store persists to (``None`` if in-memory)."""
        return self._path

    def last_issued(self, neighbor: str) -> int:
        """The most recently issued session id for ``neighbor``."""
        with self._lock:
            return self._last_issued[neighbor]

    def snapshot(self) -> dict[str, int]:
        """A copy of the last-issued ids, one per neighbor."""
        with self._lock:
            return dict(self._last_issued)

    # -- allocation ------------------------------------------------------

    def allocate(self, neighbor: str) -> int:
        """Issue the next session id for ``neighbor``.

        With a durable store the new id is persisted *before* it is
        returned, so a crash can never hand out the same id twice.  If the
        id space is exhausted or the state cannot be persisted, nothing is
        issued and :class:`SessionAllocationError` is raised; the caller's
        current session keeps its original behaviour.
        """
        with self._lock:
            current = self._last_issued[neighbor]
            candidate = current + 1
            if candidate > MAX_SESSION_ID:
                raise SessionAllocationError(
                    f"session id space exhausted for neighbor {neighbor!r}: "
                    f"{MAX_SESSION_ID} is the largest id a JSON client can "
                    "read precisely"
                )
            if self._path is not None:
                self._persist({**self._last_issued, neighbor: candidate})
            self._last_issued[neighbor] = candidate
            return candidate

    def _persist(self, state: dict[str, int]) -> None:
        """Atomically write ``state`` to the state file.  Caller holds lock."""
        assert self._path is not None
        payload = {
            "version": STATE_VERSION,
            "last_session_id": {name: state[name] for name in self._neighbors},
        }
        tmp_path = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self._path)
        except OSError as exc:
            raise SessionAllocationError(
                f"cannot persist session state to {self._path}: {exc}"
            ) from exc
