"""How long until a backend has read the prompts already sent to it.

Engines batch decoding, but read prompts one after another, and the learned
``parallel_eff`` comes from decode rates only. Live (2026-12-16): a MacBook
that had learned 4 parallel slots from short jobs was costed at no wait with
three 35k-token prompts ahead of a fourth. All four went there and took 4
minutes while the other Mac had room.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

__all__ = ["PrefillLines"]


@dataclass
class _Entry:
    request: object
    not_before: float  # monotonic; can't start being read earlier
    seconds: float  # expected time to read the uncached part


class PrefillLines:
    """One first-come-first-served line of unread prompts per backend.

    Only this router's own requests, at their own uncached size: a cached
    turn of a running conversation adds next to nothing. The clock retires
    entries, so nothing has to report that a prompt was read; :meth:`drop`
    matters when a caller gives up before that.
    """

    def __init__(self) -> None:
        self._lines: dict[str, list[_Entry]] = {}
        self._lock = threading.Lock()  # selection may run in a worker thread

    @staticmethod
    def _leave(line: list[_Entry], i: int, now: float) -> None:
        gone = line.pop(i)
        if i == 0 and line:
            # The next one starts when this one was read or given up on.
            freed = min(now, gone.not_before + gone.seconds)
            line[0].not_before = max(line[0].not_before, freed)

    def _retire(self, line: list[_Entry], now: float) -> None:
        while line and line[0].not_before + line[0].seconds <= now:
            self._leave(line, 0, now)

    def add(self, backend_id: str, request: object, seconds: float) -> None:
        if seconds <= 0:
            return
        now = time.monotonic()
        with self._lock:
            line = self._lines.setdefault(backend_id, [])
            self._retire(line, now)
            line.append(_Entry(request, now, seconds))

    def drop(self, backend_id: str, request: object) -> None:
        """This request left the backend (answered, failed or cancelled)."""
        now = time.monotonic()
        with self._lock:
            line = self._lines.get(backend_id, [])
            self._retire(line, now)
            for i, entry in enumerate(line):
                if entry.request is request:
                    self._leave(line, i, now)
                    return

    def wait_s(self, backend_id: str) -> float:
        now = time.monotonic()
        with self._lock:
            line = self._lines.get(backend_id)
            if not line:
                return 0.0
            self._retire(line, now)
            finish = now
            for n, entry in enumerate(line):
                # The first may be partly read; each later one follows on.
                start = entry.not_before if n == 0 else finish
                finish = start + entry.seconds
            return finish - now
