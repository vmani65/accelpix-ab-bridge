"""Unit tests for BarBuilder — pure python, no network/AmiBroker needed."""

import sys
from datetime import datetime, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge.accelpix_client import Snapshot
from bridge.bar_builder import BarBuilder


def snap(ltp, vol, ts, symbol="NIFTY-1", oi=100):
    return Snapshot(symbol=symbol, ltp=ltp, open=0, high=0, low=0,
                    prev_close=0, volume=vol, oi=oi, exchange_time=ts)


def t(h, m, s=0, day=15):
    return datetime(2026, 7, day, h, m, s)


def test_forming_bar_ohlc_and_volume_delta():
    b = BarBuilder()
    bars = b.on_snapshot(snap(100.0, 1000, t(10, 0, 1)))
    assert len(bars) == 1
    bar = bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == (100.0, 100.0, 100.0, 100.0)
    assert bar.start == t(10, 0, 0)
    assert not bar.final

    bars = b.on_snapshot(snap(101.5, 1400, t(10, 0, 30)))
    bar = bars[0]
    assert (bar.open, bar.high, bar.low, bar.close) == (100.0, 101.5, 100.0, 101.5)
    assert bar.volume == 400  # 1400 - 1000

    bars = b.on_snapshot(snap(99.0, 1500, t(10, 0, 59)))
    bar = bars[0]
    assert (bar.high, bar.low, bar.close) == (101.5, 99.0, 99.0)
    assert bar.volume == 500


def test_minute_rollover_finalizes_previous_bar():
    b = BarBuilder()
    b.on_snapshot(snap(100.0, 1000, t(10, 0, 5)))
    b.on_snapshot(snap(102.0, 1600, t(10, 0, 55)))
    bars = b.on_snapshot(snap(103.0, 1900, t(10, 1, 2)))

    assert len(bars) == 2
    closed, forming = bars
    assert closed.final and closed.start == t(10, 0)
    assert closed.volume == 600
    assert not forming.final and forming.start == t(10, 1)
    assert forming.open == 103.0
    # New bar volume = cum(1900) - (base 1000 + closed bar 600) = 300
    assert forming.volume == 300


def test_day_rollover_resets_volume_baseline():
    b = BarBuilder()
    b.on_snapshot(snap(100.0, 500_000, t(15, 29, 0, day=15)))
    bars = b.on_snapshot(snap(101.0, 1200, t(9, 15, 1, day=16)))
    closed, forming = bars
    assert closed.final
    # Cumulative vol dropped -> new day; first bar carries the day's vol so far.
    assert forming.volume == 1200


def test_out_of_session_ignored():
    b = BarBuilder(session_start=time(9, 15), session_end=time(15, 30))
    assert b.on_snapshot(snap(100.0, 10, t(9, 10))) == []
    assert b.on_snapshot(snap(100.0, 10, t(15, 31))) == []
    assert b.on_snapshot(snap(100.0, 10, t(9, 15))) != []


def test_zero_ltp_ignored():
    b = BarBuilder()
    assert b.on_snapshot(snap(0.0, 10, t(10, 0))) == []


def test_stale_feed_suppressed():
    b = BarBuilder(stale_after_s=120)
    # exchange_time missing -> receive time drives staleness
    assert b.on_snapshot(snap(100.0, 1000, None), at=t(10, 0, 0)) != []
    assert b.on_snapshot(snap(100.0, 1000, None), at=t(10, 1, 0)) != []   # <120s
    assert b.on_snapshot(snap(100.0, 1000, None), at=t(10, 2, 30)) == []  # >120s, unchanged
    # A move revives the feed
    assert b.on_snapshot(snap(100.5, 1001, None), at=t(10, 2, 31)) != []


def test_multiple_symbols_independent():
    b = BarBuilder()
    b.on_snapshot(snap(100.0, 1000, t(10, 0, 1), symbol="NIFTY-1"))
    bars = b.on_snapshot(snap(50.0, 200, t(10, 0, 2), symbol="BANKNIFTY-1"))
    assert bars[0].symbol == "BANKNIFTY-1"
    assert bars[0].open == 50.0
    bars = b.on_snapshot(snap(101.0, 1100, t(10, 0, 3), symbol="NIFTY-1"))
    assert bars[0].symbol == "NIFTY-1"
    assert bars[0].volume == 100


def test_flush_finalizes():
    b = BarBuilder()
    b.on_snapshot(snap(100.0, 1000, t(10, 0, 1)))
    flushed = b.flush()
    assert len(flushed) == 1 and flushed[0].final
    assert b.flush() == []
