"""Aggregates realtime /quote snapshots into fixed-interval OHLCV bars.

Design notes
------------
- All time bucketing uses IST wall-clock (Asia/Kolkata) regardless of the
  machine timezone. The snapshot's exchange (last-trade) time is preferred
  when present; otherwise the receive time is used.
- Accelpix /quote `vol` is the cumulative day volume (confirmed by the live
  nqTicker integration). Per-bar volume is the delta of the cumulative value;
  the baseline resets when a new trading day starts ("delta" mode). "per-bar"
  mode trusts vol as-is (safety valve).
- The forming bar is emitted on every update so the feeder can re-import it in
  place (AmiBroker overwrites the bar with the same timestamp). A bar is
  marked final when the next interval's first trade arrives, or - when no
  trade follows (session end, halt) - by close_expired() once the wall clock
  is past the bar's end.
- Staleness guard: /quote keeps returning the last trade for as long as
  nothing trades (overnight, weekends, holidays, halts). Such a snapshot must
  never be turned into a bar: it would overwrite the real bar of that minute
  with a flat one. A snapshot is accepted only when its last-trade time is
  within `stale_after_s` of the receive time; when the API sends no trade
  time, only after LTP / cumulative volume has been seen to change within
  `stale_after_s`. Both are measured against the wall clock, never against
  the snapshot's own timestamp (which stands still when the feed is idle).
- A snapshot that belongs to an already-closed bar is ignored, so a closed
  (and possibly reconciled) bar is never reopened.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .accelpix_client import Snapshot

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(tz=IST).replace(tzinfo=None)


@dataclass
class Bar:
    symbol: str          # accelpix ticker
    start: datetime      # naive IST bar-start
    open: float
    high: float
    low: float
    close: float
    volume: int
    oi: int
    final: bool = False


class BarBuilder:
    """Per-symbol snapshot -> bar aggregation. One instance handles all symbols."""

    def __init__(self, interval_min: int = 1,
                 session_start: time = time(9, 15),
                 session_end: time = time(15, 30),
                 volume_mode: str = "delta",
                 stale_after_s: int = 120,
                 close_grace_s: int = 10):
        self.interval_min = interval_min
        self.session_start = session_start
        self.session_end = session_end
        self.volume_mode = volume_mode
        self.stale_after_s = stale_after_s
        self.close_grace_s = close_grace_s

        self._bars: dict[str, Bar] = {}            # forming bar per symbol
        self._cum_vol_base: dict[str, int] = {}    # cumulative vol at forming-bar start
        self._last_cum: dict[str, int] = {}        # cumulative vol at last accepted snapshot
        self._last_start: dict[str, datetime] = {}  # start of the newest bar opened
        self._last_sig: dict[str, tuple] = {}      # (ltp, cum_vol) last seen
        self._last_move: dict[str, datetime] = {}  # wall-clock time the sig last changed
        self._idle: set[str] = set()               # symbols currently suppressed

    # ── public ────────────────────────────────────────────────────────────────

    def on_snapshot(self, snap: Snapshot, at: datetime | None = None) -> list[Bar]:
        """Process one snapshot received at IST wall-clock time `at`. Returns
        bars to (re-)import: possibly a finalized previous bar plus the updated
        forming bar. Empty list when the snapshot is ignored (bad data, stale
        feed, out of session, already-closed bar)."""
        if snap.ltp <= 0:
            return []

        now = at or now_ist()
        if self._is_stale(snap, now):
            return []

        ts = snap.exchange_time or now
        if not self._in_session(ts.time()):
            return []

        sym = snap.symbol
        bar_start = self._bucket(ts)
        cur = self._bars.get(sym)
        last_start = self._last_start.get(sym)
        if last_start is not None and (
                bar_start < last_start or (bar_start == last_start and cur is None)):
            return []   # belongs to a bar that is already closed

        out: list[Bar] = []
        if cur is not None and cur.start != bar_start:
            cur.final = True
            out.append(cur)
            cur = None

        if cur is None:
            # New bar. Volume baseline = cumulative vol as of the last accepted
            # snapshot, so trades between two polls land in the new bar.
            prev_cum = self._last_cum.get(sym)
            new_day = last_start is not None and last_start.date() != bar_start.date()
            if new_day:
                # First bar of a new day carries the day's volume so far.
                base = 0
            elif prev_cum is not None and snap.volume >= prev_cum:
                base = prev_cum
            else:
                # Very first snapshot, or cumulative volume glitched downwards.
                base = snap.volume
            self._cum_vol_base[sym] = base

            cur = Bar(symbol=sym, start=bar_start,
                      open=snap.ltp, high=snap.ltp, low=snap.ltp, close=snap.ltp,
                      volume=self._bar_volume(snap), oi=snap.oi)
            self._bars[sym] = cur
            self._last_start[sym] = bar_start
        else:
            cur.high = max(cur.high, snap.ltp)
            cur.low = min(cur.low, snap.ltp)
            cur.close = snap.ltp
            cur.volume = self._bar_volume(snap)
            cur.oi = snap.oi

        self._last_cum[sym] = snap.volume
        out.append(cur)
        return out

    def close_expired(self, now: datetime | None = None) -> list[Bar]:
        """Finalize forming bars whose interval ended more than `close_grace_s`
        ago (IST wall clock) without a following trade - the last bar of the
        session, or a halt. Normal rollover happens in on_snapshot()."""
        now = now or now_ist()
        out = []
        for sym, bar in list(self._bars.items()):
            expiry = bar.start + timedelta(minutes=self.interval_min,
                                           seconds=self.close_grace_s)
            if now >= expiry:
                bar.final = True
                out.append(bar)
                del self._bars[sym]
        return out

    def flush(self) -> list[Bar]:
        """Finalize and return all forming bars (shutdown)."""
        out = []
        for bar in self._bars.values():
            bar.final = True
            out.append(bar)
        self._bars.clear()
        return out

    # ── internals ─────────────────────────────────────────────────────────────

    def _bar_volume(self, snap: Snapshot) -> int:
        if self.volume_mode == "per-bar":
            return max(snap.volume, 0)
        base = self._cum_vol_base.get(snap.symbol, snap.volume)
        return max(snap.volume - base, 0)

    def _bucket(self, ts: datetime) -> datetime:
        minute = (ts.minute // self.interval_min) * self.interval_min
        return ts.replace(minute=minute, second=0, microsecond=0)

    def _in_session(self, t: time) -> bool:
        return self.session_start <= t <= self.session_end

    def _is_stale(self, snap: Snapshot, now: datetime) -> bool:
        """True when the snapshot does not reflect recent trading. `now` is the
        IST wall-clock receive time."""
        sym = snap.symbol
        sig = (snap.ltp, snap.volume)
        prev = self._last_sig.get(sym)
        if prev != sig:
            self._last_sig[sym] = sig
            if prev is not None:      # a first sighting proves nothing
                self._last_move[sym] = now

        if snap.exchange_time is not None:
            stale = (now - snap.exchange_time).total_seconds() > self.stale_after_s
        else:
            if prev is None:
                return True           # wait until the feed is seen to move
            last_move = self._last_move.get(sym)
            stale = (last_move is None
                     or (now - last_move).total_seconds() > self.stale_after_s)

        if stale and sym not in self._idle:
            self._idle.add(sym)
            log.info("[%s] feed idle (last trade %s) - no bars until it moves",
                     sym, snap.exchange_time or "time unknown")
        elif not stale and sym in self._idle:
            self._idle.discard(sym)
            log.info("[%s] feed live again", sym)
        return stale
