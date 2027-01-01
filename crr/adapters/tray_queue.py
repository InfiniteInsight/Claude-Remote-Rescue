"""tray_queue.json and tray_heartbeat.json in the state dir (#161): the tab
requests crr hands to the Windows tray app, and the app's heartbeat.

Implements ``crr.core.ports.TrayQueue``. The shapes and every state change
live in ``crr.core.tray_handoff``; this module reads the file, runs one of
those pure functions, and writes the result back, all inside one lock, so
each change is atomic against the others. That is the whole of the "one tab
never opens twice" guarantee at this layer: a claim and a withdrawal of the
same request are two read-modify-writes under the same lock, so the second
one sees what the first one did.

The lock is the queue's own (``locking.tray_lock``), not crr's mutation
lock. Every op that opens a tab already holds the mutation lock and then
waits for the app, so the app's ``crr tray poll`` must never need it.

Reads for a single value (``get``, ``heartbeat``) take no lock: every write
is an atomic replace, so a reader sees one whole document or the other.

A queue file this build cannot read (not JSON, an unknown version, a shape
it does not know) is refused with ``ContractError`` by every method that
touches it, and never overwritten: acting on half a queue is how a tab
opens twice. A heartbeat file it cannot read is simply no heartbeat, and
the next poll replaces it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping, TypeVar

from crr.adapters.locking import tray_lock
from crr.core import contracts, tray_handoff
from crr.core.journal import read_json_file, write_json_atomic

T = TypeVar("T")

Requests = list[dict[str, Any]]


class FileTrayQueue:
    def __init__(self, state_dir: Path | str) -> None:
        self._dir = Path(state_dir)
        self._queue_path = self._dir / tray_handoff.QUEUE_FILENAME
        self._heartbeat_path = self._dir / tray_handoff.HEARTBEAT_FILENAME

    # --- reading ----------------------------------------------------------

    def _read(self) -> Requests:
        """The stored requests; [] when there is no file yet. Raises
        ``ContractError`` for a file this build cannot read."""
        try:
            raw = read_json_file(self._queue_path)
        except FileNotFoundError:
            return []
        except contracts.ContractError:
            raise
        except ValueError as exc:  # not UTF-8
            raise contracts.ContractError(
                f"file {self._queue_path} cannot be decoded: {exc}") from exc
        return tray_handoff.requests_from_document(raw)

    def heartbeat(self) -> Mapping[str, Any] | None:
        try:
            raw = read_json_file(self._heartbeat_path)
        except (OSError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def get(self, request_id: str) -> Mapping[str, Any] | None:
        return tray_handoff.find(self._read(), request_id)

    # --- changing ---------------------------------------------------------

    def _change(self, step: Callable[[Requests], tuple[Requests, T]]) -> T:
        """Run one state change under the queue's lock, writing the file
        only when the change altered something."""
        with tray_lock(self._dir):
            before = self._read()
            after, answer = step(before)
            if after != before:
                write_json_atomic(self._queue_path, tray_handoff.queue_document(after))
            return answer

    def enqueue(self, request: Mapping[str, Any], *, now: float, retention: float) -> None:
        self._change(lambda requests: (
            tray_handoff.enqueue(requests, request, now=now, retention=retention), None))

    def withdraw(self, request_id: str) -> str:
        return self._change(lambda requests: tray_handoff.withdraw(requests, request_id))

    def forget(self, request_id: str) -> None:
        self._change(lambda requests: (tray_handoff.forget(requests, request_id), None))

    def complete(self, request_id: str, *, ok: bool | None, detail: str, now: float) -> str:
        return self._change(lambda requests: tray_handoff.complete(
            requests, request_id, ok=ok, detail=detail, now=now))

    def poll(self, heartbeat: Mapping[str, Any], *, now: float, claim_timeout: float,
             retention: float) -> Requests:
        contracts.validate_tray_heartbeat(heartbeat)

        def step(requests: Requests) -> tuple[Requests, Requests]:
            # Reached only once the queue has been read: a queue crr cannot
            # read gets no heartbeat, so crr is never told the app is alive
            # while it has no way to hand it anything.
            write_json_atomic(self._heartbeat_path, dict(heartbeat))
            return tray_handoff.claim(requests, now=now, claim_timeout=claim_timeout,
                                      retention=retention)

        return self._change(step)
