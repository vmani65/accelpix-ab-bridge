"""Historical backfill and gap-fill.

- Initial run: fetches `backfill_days` calendar days of closed 1-min bars per
  symbol from the intraday-history endpoint (per-bar volume, exchange bars),
  then tops up the current day's session from the datetime-range endpoint —
  the date-range endpoint returns closed days only, plus a running daily
  summary row stamped 00:00:00 for today (verified against the live API).
- Subsequent runs: fetches only from the last imported bar onward, so restarts
  and outages self-heal.
- Bars outside session hours (e.g. the 00:00:00 summary row, pre-open prints)
  are dropped so they never reach AmiBroker.
- State: state.json stores the last imported bar-start per accelpix symbol.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, time, timedelta
from pathlib import Path

from .accelpix_client import AccelpixClient, HistoryBar
from .ab_feeder import AbFeeder, csv_row
from .bar_builder import Bar, now_ist

log = logging.getLogger(__name__)

STATE_TS_FMT = "%Y-%m-%d %H:%M:%S"


class BackfillState:
    def __init__(self, path: Path):
        self.path = path
        self._last: dict[str, datetime] = {}
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                self._last = {k: datetime.strptime(v, STATE_TS_FMT)
                              for k, v in raw.get("last_bar", {}).items()}
            except (ValueError, KeyError) as e:
                log.warning("Could not parse %s (%s) - starting fresh", path, e)

    def last_bar(self, symbol: str) -> datetime | None:
        return self._last.get(symbol)

    def record(self, symbol: str, bar_start: datetime) -> None:
        prev = self._last.get(symbol)
        if prev is None or bar_start > prev:
            self._last[symbol] = bar_start

    def save(self) -> None:
        data = {"last_bar": {k: v.strftime(STATE_TS_FMT)
                             for k, v in self._last.items()}}
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _history_bar_to_bar(hb: HistoryBar, symbol: str) -> Bar:
    return Bar(symbol=symbol, start=hb.start, open=hb.open, high=hb.high,
               low=hb.low, close=hb.close, volume=hb.volume, oi=hb.oi, final=True)


def run_backfill(client: AccelpixClient, feeder: AbFeeder, state: BackfillState,
                 symbols: dict[str, str], backfill_days: int,
                 resolution_min: int = 1,
                 session_start: time = time(9, 15),
                 session_end: time = time(15, 30)) -> int:
    """Backfills every configured symbol up to now. Returns bar count imported."""
    total = 0
    now = now_ist()
    today = now.date()

    def in_session(hb: HistoryBar) -> bool:
        return session_start <= hb.start.time() <= session_end

    for apx_symbol, ab_ticker in symbols.items():
        last = state.last_bar(apx_symbol)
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
            # Resume just after the last imported bar (re-fetch it too, cheap
            # and guards against a partially-formed final bar).
            log.info("[%s] gap-fill from %s", apx_symbol, last)
            bars = [b for b in client.intraday_range(
                        apx_symbol, last, now, resolution_min)
                    if in_session(b)]

        if not bars:
            log.warning("[%s] history endpoint returned no bars", apx_symbol)
            continue

        first, latest = bars[0].start, bars[-1].start
        log.info("[%s] fetched %d bars: %s .. %s", apx_symbol, len(bars), first, latest)

        rows = [csv_row(_history_bar_to_bar(hb, apx_symbol), ab_ticker)
                for hb in bars]
        feeder.feed_rows(rows)

        state.record(apx_symbol, latest)
        total += len(bars)

    state.save()
    return total


def reconcile_closed_bar(client: AccelpixClient, feeder: AbFeeder,
                         state: BackfillState, apx_symbol: str, ab_ticker: str,
                         bar_start: datetime, resolution_min: int = 1) -> bool:
    """Replace a locally-built closed bar with the official exchange bar.
    Returns True when the official bar was found and imported."""
    end = bar_start + timedelta(minutes=resolution_min)
    try:
        bars = client.intraday_range(apx_symbol, bar_start, end, resolution_min)
    except Exception as e:  # network hiccup — local bar stays, next gap-fill heals
        log.debug("[%s] reconcile fetch failed for %s: %s", apx_symbol, bar_start, e)
        return False
    for hb in bars:
        if hb.start == bar_start:
            feeder.feed_rows([csv_row(_history_bar_to_bar(hb, apx_symbol), ab_ticker)])
            state.record(apx_symbol, bar_start)
            return True
    return False
