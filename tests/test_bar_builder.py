"""Unit tests for BarBuilder — pure python, no network/AmiBroker needed."""

import sys
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.accelpix_client import Snapshot
from bridge.bar_builder import BarBuilder


def snap(ltp, vol, ts, symbol="NIFTY-1", oi=100):
    return Snapshot(symbol=symbol, ltp=ltp, open=0, high=0, low=0,
                    prev_close=0, volume=vol, oi=oi, exchange_time=ts)


def t(h, m, s=0, day=15):
    return datetime(2026, 7, day, h, m, s)


def on(builder, s, lag_s=1):
    """Feed a snapshot as if it was received `lag_s` after its trade time."""
    return builder.on_snapshot(s, at=s.exchange_time + timedelta(seconds=lag_s))


def test_forming_bar_ohlc_and_volume_delta():
    b = BarBuilder()
    bars = on(b, snap(100.0, 1000, t(10, 0, 1)))
    assert len(bars) == 1
    bar = bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == (100.0, 100.0, 100.0, 100.0)
    assert bar.start == t(10, 0, 0)
    assert not bar.final

    bars = on(b, snap(101.5, 1400, t(10, 0, 30)))
    bar = bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == (100.0, 101.5, 100.0, 101.5)
    assert bar.volume == 400  # 1400 - 1000

    bars = on(b, snap(99.0, 1500, t(10, 0, 59)))
    bar = bars[0]
    assert (bar.high, bar.low, bar.close) == (101.5, 99.0, 99.0)
    assert bar.volume == 500


def test_minute_rollover_finalizes_previous_bar():
    b = BarBuilder()
    on(b, snap(100.0, 1000, t(10, 0, 5)))
    on(b, snap(102.0, 1600, t(10, 0, 55)))
    bars = on(b, snap(103.0, 1900, t(10, 1, 2)))

    assert len(bars) == 2
    closed, forming = bars
    assert closed.final and closed.start == t(10, 0)
    assert closed.volume == 600
    assert not forming.final and forming.start == t(10, 1)
    assert forming.open == 103.0
    # New bar volume = cum(1900) - cum at last snapshot of closed bar (1600)
    assert forming.volume == 300


def test_day_rollover_resets_volume_baseline():
    b = BarBuilder()
    on(b, snap(100.0, 500_000, t(15, 29, 0, day=15)))
    bars = on(b, snap(101.0, 1200, t(9, 15, 1, day=16)))
    closed, forming = bars
    assert closed.final
    # New day; first bar carries the day's vol so far.
    assert forming.volume == 1200


def test_out_of_session_ignored():
    b = BarBuilder(session_start=time(9, 15), session_end=time(15, 30))
    assert on(b, snap(100.0, 10, t(9, 10))) == []
    assert on(b, snap(100.0, 10, t(15, 31))) == []
    assert on(b, snap(100.0, 10, t(9, 15))) != []


def test_zero_ltp_ignored():
    b = BarBuilder()
    assert on(b, snap(0.0, 10, t(10, 0))) == []


def test_stale_feed_suppressed_without_exchange_time():
    b = BarBuilder(stale_after_s=120)
    # exchange_time missing -> a snapshot counts only once the feed has moved
    assert b.on_snapshot(snap(100.0, 1000, None), at=t(10, 0, 0)) == []   # first sighting
    assert b.on_snapshot(snap(100.0, 1000, None), at=t(10, 0, 1)) == []   # still unchanged
    assert b.on_snapshot(snap(100.5, 1001, None), at=t(10, 0, 2)) != []   # moved -> live
    assert b.on_snapshot(snap(100.5, 1001, None), at=t(10, 1, 0)) != []   # <120s since move
    assert b.on_snapshot(snap(100.5, 1001, None), at=t(10, 2, 30)) == []  # >120s, unchanged
    # A move revives the feed
    assert b.on_snapshot(snap(101.0, 1002, None), at=t(10, 2, 31)) != []


def test_old_trade_time_never_becomes_a_bar():
    """Bridge started before the open / on a holiday: /quote still returns the
    previous session's last trade. It must not overwrite that session's bar."""
    b = BarBuilder(stale_after_s=120)
    last_trade = snap(25010.0, 5_000_000, t(15, 29, 58, day=16))
    for i in range(600):   # ten minutes of polls the next morning
        at = t(9, 10, 0, day=17) + timedelta(seconds=i)
        assert b.on_snapshot(last_trade, at=at) == []

    # First real trade of the new day opens a clean bar with the day's volume.
    bars = b.on_snapshot(snap(25050.0, 900, t(9, 15, 0, day=17)), at=t(9, 15, 1, day=17))
    assert len(bars) == 1
    assert bars[0].start == t(9, 15, day=17) and not bars[0].final
    assert bars[0].open == 25050.0


def test_feed_going_idle_midday_stops_updates():
    b = BarBuilder(stale_after_s=120)
    s = snap(100.0, 1000, t(11, 0, 5))
    assert b.on_snapshot(s, at=t(11, 0, 6)) != []
    assert b.on_snapshot(s, at=t(11, 2, 0)) != []    # 115s old
    assert b.on_snapshot(s, at=t(11, 2, 6)) == []    # 121s old
    assert b.on_snapshot(snap(100.5, 1010, t(11, 5, 0)), at=t(11, 5, 1)) != []


def test_close_expired_finalizes_bar_without_following_trade():
    b = BarBuilder(close_grace_s=10)
    on(b, snap(100.0, 1000, t(15, 29, 30)))
    assert b.close_expired(t(15, 30, 5)) == []          # inside the grace period
    closed = b.close_expired(t(15, 30, 10))
    assert len(closed) == 1 and closed[0].final and closed[0].start == t(15, 29)
    assert b.close_expired(t(15, 31, 0)) == []          # only once
    assert b.flush() == []


def test_snapshot_for_closed_bar_is_ignored():
    b = BarBuilder(close_grace_s=10)
    on(b, snap(100.0, 1000, t(10, 0, 30)))
    b.close_expired(t(10, 1, 10))
    # A late print stamped inside the closed minute must not reopen it.
    assert b.on_snapshot(snap(100.5, 1050, t(10, 0, 59)), at=t(10, 1, 11)) == []
    # Trade time running backwards past the forming bar is ignored too.
    on(b, snap(101.0, 1100, t(10, 2, 1)))
    assert on(b, snap(100.0, 1100, t(10, 1, 59))) == []


def test_volume_baseline_survives_expiry_close():
    b = BarBuilder(close_grace_s=10)
    on(b, snap(100.0, 1000, t(10, 0, 5)))
    on(b, snap(100.0, 1600, t(10, 0, 50)))
    b.close_expired(t(10, 1, 10))
    bars = on(b, snap(101.0, 2000, t(10, 3, 0)))
    assert len(bars) == 1
    assert bars[0].volume == 400   # 2000 - cum at last accepted snapshot (1600)


def test_multiple_symbols_independent():
    b = BarBuilder()
    on(b, snap(100.0, 1000, t(10, 0, 1), symbol="NIFTY-1"))
    bars = on(b, snap(50.0, 200, t(10, 0, 2), symbol="BANKNIFTY-1"))
    assert bars[0].symbol == "BANKNIFTY-1"
    assert bars[0].open == 50.0
    bars = on(b, snap(101.0, 1100, t(10, 0, 3), symbol="NIFTY-1"))
    assert bars[0].symbol == "NIFTY-1"
    assert bars[0].volume == 100


def test_flush_finalizes():
    b = BarBuilder()
    on(b, snap(100.0, 1000, t(10, 0, 1)))
    flushed = b.flush()
    assert len(flushed) == 1 and flushed[0].final
    assert b.flush() == []
