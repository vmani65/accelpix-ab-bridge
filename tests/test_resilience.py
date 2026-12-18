"""Tests for the feeder's AmiBroker guard/buffering, the background history
worker, backfill retries and the live loop's error handling. AmiBroker and the
Accelpix API are replaced by fakes - no network, COM or pywin32 needed."""

import sys
import tempfile
import time as time_mod
from datetime import datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import main as bridge_main
from bridge.ab_feeder import AbFeeder
from bridge.accelpix_client import HistoryBar, Snapshot, describe_error
from bridge.backfill import BackfillState, run_backfill
from bridge.bar_builder import Bar
from bridge.history_worker import HistoryWorker

DB = r"C:\AmiBroker\Databases\Accelpix"
SYMBOLS = {"NIFTY-1": "NIFTY-I"}


# ── fakes ─────────────────────────────────────────────────────────────────────

class FakeAmiBroker:
    def __init__(self, database=DB):
        self.DatabasePath = database
        self.imports = []          # list of row lists, one per Import() call
        self.fail = False          # simulate a COM error (busy / closed)

    def Import(self, kind, filename, fmt):
        if self.fail:
            raise RuntimeError("RPC_E_CALL_REJECTED")
        self.imports.append(Path(filename).read_text().splitlines())

    def RefreshAll(self):
        pass

    @property
    def rows(self):
        return [r for batch in self.imports for r in batch]


class FakeFeeder(AbFeeder):
    """AbFeeder with the Windows-specific parts replaced."""

    def __init__(self, ab, running=True, **kw):
        self.fake_ab = ab
        self.running = running
        self.dispatch_calls = 0
        super().__init__(SYMBOLS, Path(tempfile.mkdtemp()), True, "unused",
                         kw.pop("expected_database", DB), retry_interval_s=0, **kw)

    def _install_format_file(self):
        pass

    def _process_running(self):
        return self.running

    def _dispatch(self):
        self.dispatch_calls += 1
        return self.fake_ab


def bar(minute, close=100.0, final=False):
    return Bar("NIFTY-1", datetime(2026, 7, 15, 10, minute), 100.0, 101.0, 99.0,
               close, 500, 10, final)


def hbar(start, close=200.0):
    return HistoryBar("NIFTY-1", start, 199.0, 201.0, 198.0, close, 1234, 10)


def wait_for(predicate, timeout_s=3.0):
    end = time_mod.monotonic() + timeout_s
    while time_mod.monotonic() < end:
        if predicate():
            return True
        time_mod.sleep(0.01)
    return False


# ── feeder: database guard ────────────────────────────────────────────────────

def test_feeder_requires_expected_database_when_enabled():
    try:
        FakeFeeder(FakeAmiBroker(), expected_database="")
    except ValueError as e:
        assert "amibroker_database" in str(e)
    else:
        raise AssertionError("expected ValueError")


def test_wrong_database_imports_nothing_then_recovers():
    ab = FakeAmiBroker(database=r"C:\AmiBroker\Databases\TrueData")
    f = FakeFeeder(ab)
    assert f.feed([bar(0)]) is False
    assert ab.imports == [] and f.pending_count == 1

    ab.DatabasePath = DB           # user loads the right database
    assert f.feed([bar(1)]) is True
    assert f.pending_count == 0
    assert len(ab.rows) == 2       # the buffered bar and the new one


def test_database_path_comparison_ignores_case_and_trailing_slash():
    ab = FakeAmiBroker(database="c:\\amibroker\\databases\\ACCELPIX\\")
    f = FakeFeeder(ab)
    assert f.feed([bar(0)]) is True and len(ab.rows) == 1


def test_never_launches_amibroker_when_it_is_not_running():
    ab = FakeAmiBroker()
    f = FakeFeeder(ab, running=False)
    assert f.feed([bar(0)]) is False
    assert f.dispatch_calls == 0 and f.pending_count == 1

    f.running = True               # user starts AmiBroker
    assert f.retry_pending() is True
    assert f.dispatch_calls == 1 and len(ab.rows) == 1


# ── feeder: COM failures ──────────────────────────────────────────────────────

def test_com_error_buffers_latest_row_per_bar_and_reconnects():
    ab = FakeAmiBroker()
    f = FakeFeeder(ab)
    assert f.feed([bar(0, close=100.0)]) is True

    ab.fail = True                 # modal dialog / AmiBroker restarting
    assert f.feed([bar(1, close=100.5)]) is False      # must not raise
    assert f.feed([bar(1, close=100.7)]) is False      # same bar, newer values
    assert f.feed([bar(2, close=101.0)]) is False
    assert f.pending_count == 2

    ab.fail = False
    before = f.dispatch_calls
    assert f.retry_pending() is True
    assert f.dispatch_calls == before + 1              # stale COM reference dropped
    delivered = ab.imports[-1]
    assert len(delivered) == 2
    assert delivered[0].startswith("NIFTY-I,2026-07-15,10:01:00") and ",100.70," in delivered[0]
    assert f.pending_count == 0


def test_disabled_feeder_never_touches_amibroker():
    f = AbFeeder(SYMBOLS, Path(tempfile.mkdtemp()), False, "unused")
    assert f.feed([bar(0)]) is True and f.pending_count == 0


# ── state ─────────────────────────────────────────────────────────────────────

def test_state_hold_and_persist_flag():
    path = Path(tempfile.mkdtemp()) / "state.json"
    s = BackfillState(path)
    s.record("NIFTY-1", datetime(2026, 7, 10, 15, 29))
    s.hold("NIFTY-1")
    s.record("NIFTY-1", datetime(2026, 7, 15, 10, 0))      # ignored while held
    assert s.last_bar("NIFTY-1") == datetime(2026, 7, 10, 15, 29)
    s.release("NIFTY-1")
    s.record("NIFTY-1", datetime(2026, 7, 15, 10, 0))
    s.save()
    assert BackfillState(path).last_bar("NIFTY-1") == datetime(2026, 7, 15, 10, 0)

    dry = BackfillState(path, persist=False)               # dry-run: read-only
    dry.record("NIFTY-1", datetime(2026, 7, 16, 10, 0))
    dry.save()
    assert BackfillState(path).last_bar("NIFTY-1") == datetime(2026, 7, 15, 10, 0)


def test_save_state_waits_for_delivery():
    ab = FakeAmiBroker()
    f = FakeFeeder(ab)
    path = Path(tempfile.mkdtemp()) / "state.json"
    s = BackfillState(path)
    ab.fail = True
    f.feed([bar(0, final=True)])
    s.record("NIFTY-1", bar(0).start)
    assert bridge_main.save_state(s, f) is False and not path.exists()
    ab.fail = False
    f.retry_pending()
    assert bridge_main.save_state(s, f) is True and path.exists()


# ── backfill ──────────────────────────────────────────────────────────────────

class FlakyHistoryClient:
    """intraday_range fails `failures` times, then returns `bars`."""

    def __init__(self, bars, failures=0, missing_first=0):
        self.bars = bars
        self.failures = failures
        self.missing_first = missing_first     # successful-but-empty responses
        self.calls = []

    def intraday_range(self, symbol, start, end, resolution_min=1, timeout_s=None):
        self.calls.append((symbol, start, end))
        if self.failures > 0:
            self.failures -= 1
            raise requests.ConnectionError(
                "Max retries exceeded with url: /quote?api_token=SECRETKEY123")
        if self.missing_first > 0:
            self.missing_first -= 1
            return []
        return [b for b in self.bars if start <= b.start <= end]

    def intraday_history(self, symbol, start, end, resolution_min=1):
        return []


def _state_with_last(last):
    s = BackfillState(Path(tempfile.mkdtemp()) / "state.json")
    s.record("NIFTY-1", last)
    return s


def test_backfill_retries_then_succeeds_and_resyncs_whole_last_day():
    yday = (datetime.now() - timedelta(days=1)).replace(microsecond=0)
    bars = [hbar(yday.replace(hour=9, minute=15, second=0)),
            hbar(yday.replace(hour=12, minute=0, second=0))]
    client = FlakyHistoryClient(bars, failures=2)
    ab = FakeAmiBroker()
    feeder = FakeFeeder(ab)
    state = _state_with_last(yday.replace(hour=12, minute=0, second=0))

    n, failed = run_backfill(client, feeder, state, SYMBOLS, 45,
                             retry_delays_s=(0.0, 0.0))
    assert (n, failed) == (2, [])
    assert len(client.calls) == 3
    # Resumes from that day's session start, so the 09:15 bar is re-imported.
    assert client.calls[-1][1] == yday.replace(hour=9, minute=15, second=0)
    assert len(ab.rows) == 2


def test_backfill_reports_failed_symbol_instead_of_raising():
    client = FlakyHistoryClient([], failures=99)
    feeder = FakeFeeder(FakeAmiBroker())
    last = datetime(2026, 7, 10, 15, 29)
    state = _state_with_last(last)
    n, failed = run_backfill(client, feeder, state, SYMBOLS, 45,
                             retry_delays_s=(0.0,))
    assert (n, failed) == (0, ["NIFTY-1"])
    assert state.last_bar("NIFTY-1") == last


def test_describe_error_hides_the_api_token():
    e = requests.ConnectionError("... url: /quote?api_token=SECRETKEY123")
    assert "SECRETKEY123" not in describe_error(e)
    resp = requests.Response()
    resp.status_code = 503
    assert describe_error(requests.HTTPError("x api_token=SECRETKEY123", response=resp)) == "HTTP 503"


# ── history worker ────────────────────────────────────────────────────────────

def _worker(client, fetch_backfill=None, **kw):
    w = HistoryWorker(client, fetch_backfill or (lambda c, s, since: []),
                      reconcile_delays_s=kw.pop("reconcile_delays_s", (0.0, 0.01, 0.01, 0.01)),
                      backfill_retry_s=(0.01,), **kw)
    w.start()
    return w


def test_reconcile_retries_until_the_official_bar_is_published():
    start = datetime(2026, 7, 15, 10, 0)
    # one network error, then one "not published yet", then the bar
    client = FlakyHistoryClient([hbar(start)], failures=1, missing_first=1)
    w = _worker(client)
    try:
        w.request_reconcile("NIFTY-1", start)
        results = []
        assert wait_for(lambda: results.extend(w.drain()) or results)
        assert results[0].kind == "reconcile" and results[0].bars[0].start == start
        assert results[0].attempts == 3
    finally:
        w.stop()


def test_reconcile_gives_up_after_all_attempts():
    start = datetime(2026, 7, 15, 10, 0)
    client = FlakyHistoryClient([], failures=0)        # bar never appears
    w = _worker(client, reconcile_delays_s=(0.0, 0.01, 0.01))
    try:
        w.request_reconcile("NIFTY-1", start)
        assert wait_for(lambda: len(client.calls) == 3)
        time_mod.sleep(0.1)
        assert len(client.calls) == 3 and w.drain() == []
    finally:
        w.stop()


def test_request_reconcile_does_not_block_the_caller():
    class SlowClient(FlakyHistoryClient):
        def intraday_range(self, *a, **kw):
            time_mod.sleep(0.5)
            return super().intraday_range(*a, **kw)

    start = datetime(2026, 7, 15, 10, 0)
    w = _worker(SlowClient([hbar(start)]))
    try:
        t0 = time_mod.monotonic()
        w.request_reconcile("NIFTY-1", start)
        w.drain()
        assert time_mod.monotonic() - t0 < 0.1
        assert wait_for(lambda: len(w.drain()) == 1)
    finally:
        w.stop()


def test_deferred_backfill_retries_until_success():
    calls = []

    def fetch(client, symbol, since):
        calls.append(since)
        if len(calls) < 3:
            raise requests.Timeout("api_token=SECRETKEY123")
        return [hbar(datetime(2026, 7, 15, 9, 15))]

    since = datetime(2026, 7, 10, 15, 29)
    w = _worker(None, fetch)
    try:
        w.request_backfill("NIFTY-1", since)
        results = []
        assert wait_for(lambda: results.extend(w.drain()) or results)
        assert results[0].kind == "backfill" and len(results[0].bars) == 1
        assert calls == [since, since, since]
    finally:
        w.stop()


# ── main: session window + live loop ──────────────────────────────────────────

def _cfg(**kw):
    base = dict(symbols=SYMBOLS, session_start=time(9, 15), session_end=time(15, 30),
                skip_weekends=True, bar_interval_min=1, volume_mode="delta",
                poll_interval_ms=10, reconcile_closed_bars=True)
    base.update(kw)
    return SimpleNamespace(**base)


def test_session_window_skips_weekends():
    cfg = _cfg()
    assert bridge_main.in_session_window(cfg, datetime(2026, 7, 17, 10, 0))        # Friday
    assert not bridge_main.in_session_window(cfg, datetime(2026, 7, 18, 10, 0))    # Saturday
    assert not bridge_main.in_session_window(cfg, datetime(2026, 7, 19, 10, 0))    # Sunday
    assert not bridge_main.in_session_window(cfg, datetime(2026, 7, 17, 8, 0))
    assert bridge_main.in_session_window(_cfg(skip_weekends=False),
                                         datetime(2026, 7, 18, 10, 0))


def test_live_loop_survives_amibroker_outage_and_reconciles_in_background():
    """A simulated trading minute: AmiBroker rejects imports for a while, the
    loop keeps polling, and everything (incl. the official bar) arrives."""
    clock = {"now": datetime(2026, 7, 15, 10, 0, 0)}       # a Wednesday

    class QuoteClient:
        polls = 0

        def quotes(self, symbols):
            QuoteClient.polls += 1
            clock["now"] += timedelta(seconds=5)           # 5 simulated s per poll
            n = QuoteClient.polls
            return [Snapshot("NIFTY-1", 100.0 + n, 0, 0, 0, 0, 1000 + 10 * n, 5,
                             clock["now"] - timedelta(seconds=1))]

    ab = FakeAmiBroker()
    feeder = FakeFeeder(ab)
    state = BackfillState(Path(tempfile.mkdtemp()) / "state.json")
    official = hbar(datetime(2026, 7, 15, 10, 0), close=777.0)
    worker = _worker(FlakyHistoryClient([official], failures=1))
    stop = {"stop": False}

    real_now = bridge_main.now_ist
    bridge_main.now_ist = lambda: clock["now"]
    try:
        orig_quotes = QuoteClient.quotes

        def quotes(self, symbols):
            ab.fail = 3 <= QuoteClient.polls < 8           # outage for a few polls
            if QuoteClient.polls >= 30:
                stop["stop"] = True
            return orig_quotes(self, symbols)

        QuoteClient.quotes = quotes
        bridge_main.live_loop(_cfg(), QuoteClient(), feeder, state, worker, None, stop)
    finally:
        bridge_main.now_ist = real_now
        worker.stop()

    assert QuoteClient.polls >= 30                         # the loop never died
    assert feeder.pending_count == 0
    rows = ab.rows
    # The 10:00 bar ends up as the official one (close 777.00), imported last.
    ten = [r for r in rows if r.startswith("NIFTY-I,2026-07-15,10:00:00")]
    assert ten and ",777.00," in ten[-1]
    assert any(r.startswith("NIFTY-I,2026-07-15,10:01:00") for r in rows)
    assert state.last_bar("NIFTY-1") >= datetime(2026, 7, 15, 10, 1)
    assert state.path.exists()
