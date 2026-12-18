"""Historical backfill and gap-fill.

- Initial run: fetches `backfill_days` calendar days of closed 1-min bars per
  symbol from the intraday-history endpoint (per-bar volume, exchange bars),
  then tops up the current day's session from the datetime-range endpoint —
  the date-range endpoint returns closed days only, plus a running daily
  summary row stamped 00:00:00 for today (verified against the live API).
- Subsequent runs: re-fetch from the session start of the day of the last
  imported bar. Restarts and outages self-heal, and so does every bar of that
  day that was built locally and never reconciled.
- Bars outside session hours (e.g. the 00:00:00 summary row, pre-open prints)
  are dropped so they never reach AmiBroker.
- A failed fetch is retried a few times; a symbol that still fails is reported
  to the caller instead of aborting the run.
- State: state.json stores the last imported bar-start per accelpix symbol. It
  must only be saved once the feeder has delivered everything (see main.py).
"""

from __future__ import annotations

import json
import logging
import time as time_mod
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Callable

import requests

from .accelpix_client import AccelpixClient, HistoryBar, describe_error
from .ab_feeder import AbFeeder, csv_row
from .bar_builder import Bar, now_ist

log = logging.getLogger(__name__)

STATE_TS_FMT = "%Y-%m-%d %H:%M:%S"
RETRY_DELAYS_S = (5.0, 15.0)   # pauses between startup attempts per symbol

# What a failed history request raises: transport/HTTP errors and bad JSON.
FETCH_ERRORS = (requests.RequestException, ValueError)


class BackfillState:
    """Last bar per symbol that is known to be in AmiBroker.

    `persist=False` (dry-run / feeding disabled) reads the file but never
    writes it: bars that only went to CSV must not count as imported.
    A symbol on hold ignores record() - used while its backfill is still
    outstanding, so live bars cannot move the resume point past the gap."""

    def __init__(self, path: Path, persist: bool = True):
        self.path = path
        self.persist = persist
        self._last: dict[str, datetime] = {}
        self._held: set[str] = set()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self._last = {k: datetime.strptime(v, STATE_TS_FMT)
                              for k, v in raw.get("last_bar", {}).items()}
            except (ValueError, KeyError) as e:
                log.warning("Could not parse %s (%s) - starting fresh", path, e)

    def last_bar(self, symbol: str) -> datetime | None:
        return self._last.get(symbol)

    def hold(self, symbol: str) -> None:
        self._held.add(symbol)

    def release(self, symbol: str) -> None:
        self._held.discard(symbol)

    def record(self, symbol: str, bar_start: datetime) -> None:
        if symbol in self._held:
            return
        prev = self._last.get(symbol)
        if prev is None or bar_start > prev:
            self._last[symbol] = bar_start

    def save(self) -> None:
        if not self.persist:
            return
        data = {"last_bar": {k: v.strftime(STATE_TS_FMT)
                             for k, v in self._last.items()}}
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def history_bar_to_bar(hb: HistoryBar, symbol: str) -> Bar:
    return Bar(symbol=symbol, start=hb.start, open=hb.open, high=hb.high,
               low=hb.low, close=hb.close, volume=hb.volume, oi=hb.oi, final=True)


def fetch_backfill_bars(client: AccelpixClient, apx_symbol: str,
                        last: datetime | None, backfill_days: int,
                        resolution_min: int = 1,
                        session_start: time = time(9, 15),
                        session_end: time = time(15, 30),
                        closed_only: bool = False) -> list[HistoryBar]:
    """Fetch (network only, nothing imported) the history one symbol needs:
    `backfill_days` when `last` is None, otherwise everything from the session
    start of `last`'s day. `closed_only` drops the bar that is still forming -
    used when the live loop is already building it."""
    now = now_ist()
    today = now.date()

    def in_session(hb: HistoryBar) -> bool:
        return session_start <= hb.start.time() <= session_end

    if last is None:
        start_date = today - timedelta(days=backfill_days)
        log.info("[%s] initial backfill from %s (%d days)",
                 apx_symbol, start_date, backfill_days)
        bars = [b for b in client.intraday_history(
                    apx_symbol, start_date, today, resolution_min)
                if in_session(b)]
        # Today's minutes come from the datetime-range endpoint.
        day_start = datetime.combine(today, session_start)
        if now > day_start:
            seen = {b.start for b in bars}
            todays = client.intraday_range(apx_symbol, day_start, now,
                                           resolution_min)
            bars += [b for b in todays
                     if in_session(b) and b.start not in seen]
            bars.sort(key=lambda b: b.start)
    else:
        # Re-sync the whole day of the last imported bar, not just the bars
        # after it: live bars whose reconciliation never succeeded are
        # replaced by the official ones.
        since = datetime.combine(last.date(), session_start)
        log.info("[%s] gap-fill from %s (last bar %s)", apx_symbol, since, last)
        bars = [b for b in client.intraday_range(
                    apx_symbol, since, now, resolution_min)
                if in_session(b)]

    if closed_only:
        cutoff = now - timedelta(minutes=resolution_min)
        bars = [b for b in bars if b.start <= cutoff]
    return bars


def import_history_bars(feeder: AbFeeder, state: BackfillState, apx_symbol: str,
                        ab_ticker: str, bars: list[HistoryBar]) -> int:
    """Feed history bars and advance the state. Returns the bar count."""
    if not bars:
        return 0
    feeder.feed_rows([csv_row(history_bar_to_bar(hb, apx_symbol), ab_ticker)
                      for hb in bars])
    state.record(apx_symbol, bars[-1].start)
    return len(bars)


def _wait(seconds: float, should_stop: Callable[[], bool]) -> None:
    end = time_mod.monotonic() + seconds
    while not should_stop():
        left = end - time_mod.monotonic()
        if left <= 0:
            return
        time_mod.sleep(min(left, 0.5))


def run_backfill(client: AccelpixClient, feeder: AbFeeder, state: BackfillState,
                 symbols: dict[str, str], backfill_days: int,
                 resolution_min: int = 1,
                 session_start: time = time(9, 15),
                 session_end: time = time(15, 30),
                 retry_delays_s: tuple[float, ...] = RETRY_DELAYS_S,
                 should_stop: Callable[[], bool] = lambda: False,
                 ) -> tuple[int, list[str]]:
    """Backfills every configured symbol up to now.

    Returns (bars imported, accelpix symbols whose history could not be
    fetched). The caller saves the state."""
    total = 0
    failed: list[str] = []
    attempts = len(retry_delays_s) + 1

    for apx_symbol, ab_ticker in symbols.items():
        bars = None
        for attempt in range(1, attempts + 1):
            if should_stop():
                break
            try:
                bars = fetch_backfill_bars(
                    client, apx_symbol, state.last_bar(apx_symbol), backfill_days,
                    resolution_min, session_start, session_end)
                break
            except FETCH_ERRORS as e:
                log.warning("[%s] backfill attempt %d/%d failed: %s", apx_symbol,
                            attempt, attempts, describe_error(e))
                if attempt < attempts:
                    _wait(retry_delays_s[attempt - 1], should_stop)

        if bars is None:
            failed.append(apx_symbol)
            continue
        if not bars:
            log.warning("[%s] history endpoint returned no bars", apx_symbol)
            continue

        log.info("[%s] fetched %d bars: %s .. %s", apx_symbol, len(bars),
                 bars[0].start, bars[-1].start)
        total += import_history_bars(feeder, state, apx_symbol, ab_ticker, bars)

    return total, failed
