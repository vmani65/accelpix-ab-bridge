"""Aggregates realtime /quote snapshots into fixed-interval OHLCV bars.

Design notes
------------
- All time bucketing uses IST wall-clock (Asia/Kolkata) regardless of the
  machine timezone. The snapshot's exchange time is preferred when present;
  otherwise the current IST time is used.
- Accelpix /quote `vol` is the cumulative day volume (confirmed by the live
  nqTicker integration). Per-bar volume is the delta of the cumulative value;
  a drop in cumulative volume means a new trading day started, so the baseline
  resets ("delta" mode). "per-bar" mode trusts vol as-is (safety valve).
- The forming bar is emitted on every update so the feeder can re-import it in
  place (AmiBroker overwrites the bar with the same timestamp). When the
  interval rolls over, the previous bar is marked final.
- Staleness guard: NIFTY futures trade many times a second; if neither LTP nor
  cumulative volume changes for `stale_after_s`, the feed is treated as idle
  (holiday / halted / market closed) and no updates are emitted until it moves.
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
                 stale_after_s: int = 120):
        self.interval_min = interval_min
        self.session_start = session_start
        self.session_end = session_end
        self.volume_mode = volume_mode
        self.stale_after_s = stale_after_s

        self._bars: dict[str, Bar] = {}          # forming bar per symbol
        self._cum_vol_base: dict[str, int] = {}  # cumulative vol at forming-bar start
        self._last_sig: dict[str, tuple] = {}    # (ltp, cum_vol) last seen
        self._last_move: dict[str, datetime] = {}  # when the sig last changed

    # ── public ────────────────────────────────────────────────────────────────

    def on_snapshot(self, snap: Snapshot, at: datetime | None = None) -> list[Bar]:
        """Process one snapshot. Returns bars to (re-)import: possibly a
        finalized previous bar plus the updated forming bar. Empty list when
        the snapshot is ignored (bad data, out of session, stale feed)."""
        if snap.ltp <= 0:
            return []

        ts = snap.exchange_time or at or now_ist()
        if not self._in_session(ts.time()):
            return []

        if self._is_stale(snap, ts):
            return []

        bar_start = self._bucket(ts)
        out: list[Bar] = []

        cur = self._bars.get(snap.symbol)
        if cur is not None and cur.start != bar_start:
            cur.final = True
            out.append(cur)
            cur = None

        if cur is None:
            # New bar. Volume baseline = cumulative vol *before* this snapshot's
            # trades where possible: use the previous baseline + previous bar
            # volume; fall back to current cum vol on the very first snapshot.
            prev_base = self._cum_vol_base.get(snap.symbol)
            prev_bar = out[-1] if out else None
            if prev_base is not None and prev_bar is not None and snap.volume >= prev_base:
                base = prev_base + prev_bar.volume
            else:
                base = snap.volume
            if snap.volume < (prev_base or 0):
                # Cumulative volume went down -> new trading day; reset baseline
                # so the first bar of the day doesn't get a huge negative/zero.
                base = 0 if self.volume_mode == "delta" else snap.volume
            self._cum_vol_base[snap.symbol] = base

            cur = Bar(symbol=snap.symbol, start=bar_start,
                      open=snap.ltp, high=snap.ltp, low=snap.ltp, close=snap.ltp,
                      volume=self._bar_volume(snap), oi=snap.oi)
            self._bars[snap.symbol] = cur
        else:
            cur.high = max(cur.high, snap.ltp)
            cur.low = min(cur.low, snap.ltp)
            cur.close = snap.ltp
            cur.volume = self._bar_volume(snap)
            cur.oi = snap.oi

        out.append(cur)
        return out

    def flush(self) -> list[Bar]:
        """Finalize and return all forming bars (shutdown / session end)."""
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

    def _is_stale(self, snap: Snapshot, ts: datetime) -> bool:
        sig = (snap.ltp, snap.volume)
        if self._last_sig.get(snap.symbol) != sig:
            self._last_sig[snap.symbol] = sig
            self._last_move[snap.symbol] = ts
            return False
        last_move = self._last_move.get(snap.symbol)
        if last_move is None:
            self._last_move[snap.symbol] = ts
            return False
        stale = (ts - last_move) > timedelta(seconds=self.stale_after_s)
        if stale:
            log.debug("%s stale for >%ss - suppressing updates",
                      snap.symbol, self.stale_after_s)
        return stale
