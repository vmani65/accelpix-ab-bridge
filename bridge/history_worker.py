"""Runs history-endpoint requests on a background thread.

The live loop polls /quote once a second. A history request can take many
seconds, so it must not run on that thread: every poll skipped is a tick the
forming bar never sees. This worker does the HTTP only; the main thread picks
up finished results with drain() and does the import (AmiBroker COM stays on
one thread).

Two kinds of job:
- reconcile: fetch the official exchange bar for one closed minute. The first
  attempt waits a few seconds because the history endpoint may publish the bar
  slightly after the minute ends; a missing bar or a failed request is retried
  on a growing delay. When all attempts are used up the locally built bar
  stays, and the next start's gap-fill re-syncs that day.
- backfill: a startup backfill that failed, retried until it succeeds.

The worker needs its own AccelpixClient - a requests.Session must not be
shared between threads.
"""

from __future__ import annotations

import heapq
import itertools
import logging
import queue
import threading
import time as time_mod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from .accelpix_client import AccelpixClient, HistoryBar, describe_error

log = logging.getLogger(__name__)

# Seconds to wait before each reconcile attempt (first one included).
RECONCILE_DELAYS_S = (3.0, 5.0, 10.0, 20.0, 40.0, 60.0, 120.0, 300.0)
# Seconds between deferred-backfill attempts; the last value repeats forever.
BACKFILL_RETRY_S = (30.0, 60.0, 120.0, 300.0)
RECONCILE_TIMEOUT_S = 10.0

BackfillFetch = Callable[[AccelpixClient, str, "datetime | None"], "list[HistoryBar]"]


@dataclass
class HistoryResult:
    kind: str                  # "reconcile" | "backfill"
    symbol: str                # accelpix ticker
    bars: list[HistoryBar]
    attempts: int = 1


@dataclass(order=True)
class _Job:
    due: float                                  # monotonic time of next attempt
    seq: int
    kind: str = field(compare=False)
    symbol: str = field(compare=False)
    bar_start: datetime | None = field(compare=False, default=None)  # reconcile
    since: datetime | None = field(compare=False, default=None)      # backfill
    attempt: int = field(compare=False, default=0)                   # attempts made


class HistoryWorker:
    def __init__(self, client: AccelpixClient, fetch_backfill: BackfillFetch,
                 resolution_min: int = 1,
                 reconcile_delays_s: tuple[float, ...] = RECONCILE_DELAYS_S,
                 backfill_retry_s: tuple[float, ...] = BACKFILL_RETRY_S,
                 reconcile_timeout_s: float = RECONCILE_TIMEOUT_S):
        self._client = client
        self._fetch_backfill = fetch_backfill
        self._resolution_min = resolution_min
        self._reconcile_delays = reconcile_delays_s
        self._backfill_retry = backfill_retry_s
        self._reconcile_timeout = reconcile_timeout_s

        self._jobs: list[_Job] = []
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._stopping = False
        self._results: queue.Queue[HistoryResult] = queue.Queue()
        self._thread = threading.Thread(target=self._run, name="history-worker",
                                        daemon=True)

    # ── called from the main thread ───────────────────────────────────────────

    def start(self) -> None:
        self._thread.start()

    def stop(self, join_timeout_s: float = 2.0) -> None:
        with self._cv:
            self._stopping = True
            self._cv.notify_all()
        if self._thread.is_alive():
            self._thread.join(join_timeout_s)

    def request_reconcile(self, symbol: str, bar_start: datetime) -> None:
        self._push(_Job(time_mod.monotonic() + self._reconcile_delays[0],
                        next(self._seq), "reconcile", symbol, bar_start=bar_start))

    def request_backfill(self, symbol: str, since: datetime | None) -> None:
        """Retry a failed startup backfill. `since` is the symbol's last
        imported bar at the time of the failure (None = full initial backfill)."""
        self._push(_Job(time_mod.monotonic() + self._backfill_retry[0],
                        next(self._seq), "backfill", symbol, since=since))

    def drain(self) -> list[HistoryResult]:
        """Finished results, oldest first. Never blocks."""
        out = []
        while True:
            try:
                out.append(self._results.get_nowait())
            except queue.Empty:
                return out

    # ── worker thread ─────────────────────────────────────────────────────────

    def _push(self, job: _Job) -> None:
        with self._cv:
            heapq.heappush(self._jobs, job)
            self._cv.notify_all()

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._stopping:
                    if not self._jobs:
                        self._cv.wait()
                        continue
                    wait = self._jobs[0].due - time_mod.monotonic()
                    if wait <= 0:
                        break
                    self._cv.wait(wait)
                if self._stopping:
                    return
                job = heapq.heappop(self._jobs)
            if job.kind == "reconcile":
                self._do_reconcile(job)
            else:
                self._do_backfill(job)

    def _fetch(self, job: _Job, fetch: Callable[[], list[HistoryBar]]
               ) -> tuple[list[HistoryBar] | None, str]:
        """Run one fetch. Returns (bars, "") or (None, reason)."""
        job.attempt += 1
        try:
            return fetch(), ""
        except Exception as e:  # must not kill the thread; describe_error keeps the token out
            return None, describe_error(e)

    def _do_reconcile(self, job: _Job) -> None:
        end = job.bar_start + timedelta(minutes=self._resolution_min)
        bars, reason = self._fetch(job, lambda: self._client.intraday_range(
            job.symbol, job.bar_start, end, self._resolution_min,
            timeout_s=self._reconcile_timeout))
        hit = next((b for b in bars or [] if b.start == job.bar_start), None)
        if hit is not None:
            self._results.put(HistoryResult("reconcile", job.symbol, [hit], job.attempt))
            return
        if job.attempt < len(self._reconcile_delays):
            job.due = time_mod.monotonic() + self._reconcile_delays[job.attempt]
            self._push(job)
            return
        log.warning("[%s] no official bar for %s after %d attempts (%s) - "
                    "local bar kept; the next start re-syncs that day",
                    job.symbol, job.bar_start, job.attempt,
                    reason or "not published")

    def _do_backfill(self, job: _Job) -> None:
        bars, reason = self._fetch(job, lambda: self._fetch_backfill(
            self._client, job.symbol, job.since))
        if bars is not None:
            self._results.put(HistoryResult("backfill", job.symbol, bars, job.attempt))
            return
        delay = self._backfill_retry[min(job.attempt, len(self._backfill_retry) - 1)]
        log.warning("[%s] deferred backfill attempt %d failed: %s - retrying in %.0fs",
                    job.symbol, job.attempt, reason, delay)
        job.due = time_mod.monotonic() + delay
        self._push(job)
