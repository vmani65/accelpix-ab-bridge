"""Entry point for the Accelpix -> AmiBroker bridge.

Usage:
  python -m bridge.main                    # backfill + live feed (per config.json)
  python -m bridge.main --backfill-only    # seed/heal history, then exit
  python -m bridge.main --dry-run          # never touches AmiBroker; CSV output only
  python -m bridge.main --duration 300     # stop the live loop after N seconds
  python -m bridge.main --config path.json # non-default config location

Safety: AmiBroker is contacted only when config.json has "feeder_enabled": true
AND --dry-run is not passed, and only while it has the database named by
"amibroker_database" loaded. Everything else runs standalone.

Resilience: once started, the live loop keeps running through API errors and
through AmiBroker being closed, busy or restarted. Bars are buffered and
delivered when AmiBroker is back; history requests (backfill retries, closed-
bar reconciliation) run on a background thread so they never delay a poll.
"""

from __future__ import annotations

import argparse
import functools
import logging
import logging.handlers
import signal
import sys
import time as time_mod
from datetime import datetime, timedelta

from .accelpix_client import AccelpixClient
from .ab_feeder import AbFeeder, csv_row
from .backfill import (BackfillState, fetch_backfill_bars, history_bar_to_bar,
                       import_history_bars, run_backfill)
from .bar_builder import Bar, BarBuilder, now_ist
from .config import Config, load_config
from .history_worker import HistoryWorker

log = logging.getLogger("bridge")

OFF_SESSION_SLEEP_S = 2.0     # short: history results still arrive after the close
STATE_SAVE_EVERY_S = 60.0


def setup_logging(cfg: Config) -> None:
    cfg.log_path.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-5s %(name)s - %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)

    fileh = logging.handlers.TimedRotatingFileHandler(
        cfg.log_path / "bridge.log", when="midnight", backupCount=14,
        encoding="utf-8")
    fileh.setFormatter(fmt)
    root.addHandler(fileh)


def in_session_window(cfg: Config, now: datetime, margin_min: int = 5) -> bool:
    """True when inside session hours (with a small margin either side) on a
    day the exchange can be open."""
    if cfg.skip_weekends and now.weekday() >= 5:
        return False
    start = (datetime.combine(now.date(), cfg.session_start)
             - timedelta(minutes=margin_min)).time()
    end = (datetime.combine(now.date(), cfg.session_end)
           + timedelta(minutes=margin_min)).time()
    return start <= now.time() <= end


def _sleep(seconds: float, stop_flag: dict) -> None:
    """Sleep that ends early when shutdown is requested."""
    end = time_mod.monotonic() + seconds
    while not stop_flag["stop"]:
        left = end - time_mod.monotonic()
        if left <= 0:
            return
        time_mod.sleep(min(left, 0.5))


def save_state(state: BackfillState, feeder: AbFeeder) -> bool:
    """Persist the resume point - but only when every bar it covers has really
    been imported. While rows are still buffered the file keeps its last good
    value, so a restart re-fetches whatever never reached AmiBroker."""
    if feeder.pending_count:
        return False
    state.save()
    return True


def apply_history_results(cfg: Config, worker: HistoryWorker, feeder: AbFeeder,
                          state: BackfillState) -> None:
    """Import whatever the background history worker has finished."""
    for res in worker.drain():
        ab_ticker = cfg.symbols.get(res.symbol, res.symbol)
        if res.kind == "reconcile":
            hb = res.bars[0]
            feeder.feed_rows([csv_row(history_bar_to_bar(hb, res.symbol), ab_ticker)])
            log.info("[%s] bar %s [reconciled] (o=%.2f h=%.2f l=%.2f c=%.2f v=%d)",
                     res.symbol, hb.start.strftime("%H:%M"), hb.open, hb.high,
                     hb.low, hb.close, hb.volume)
        else:
            state.release(res.symbol)
            n = import_history_bars(feeder, state, res.symbol, ab_ticker, res.bars)
            log.info("[%s] deferred backfill complete: %d bars (attempt %d)",
                     res.symbol, n, res.attempts)


def live_loop(cfg: Config, client: AccelpixClient, feeder: AbFeeder,
              state: BackfillState, worker: HistoryWorker,
              duration_s: float | None, stop_flag: dict) -> None:
    builder = BarBuilder(
        interval_min=cfg.bar_interval_min,
        session_start=cfg.session_start,
        session_end=cfg.session_end,
        volume_mode=cfg.volume_mode,
    )
    apx_symbols = list(cfg.symbols.keys())
    poll_s = cfg.poll_interval_ms / 1000.0
    started = time_mod.monotonic()
    last_state_save = time_mod.monotonic()
    error_streak = 0

    def handle(bars: list[Bar]) -> None:
        if not bars:
            return
        feeder.feed(bars)
        for bar in bars:
            if not bar.final:
                continue
            state.record(bar.symbol, bar.start)
            log.info("[%s] bar %s closed (o=%.2f h=%.2f l=%.2f c=%.2f v=%d)",
                     bar.symbol, bar.start.strftime("%H:%M"), bar.open,
                     bar.high, bar.low, bar.close, bar.volume)
            if cfg.reconcile_closed_bars:
                worker.request_reconcile(bar.symbol, bar.start)

    log.info("Live loop started: symbols=%s poll=%.2fs feeder_enabled=%s",
             apx_symbols, poll_s, feeder.feeder_enabled)

    while not stop_flag["stop"]:
        if duration_s is not None and time_mod.monotonic() - started >= duration_s:
            log.info("Duration limit reached - stopping live loop.")
            break

        tick_start = time_mod.monotonic()

        # Housekeeping that must run in and out of session.
        apply_history_results(cfg, worker, feeder, state)
        feeder.retry_pending()
        handle(builder.close_expired(now_ist()))
        if time_mod.monotonic() - last_state_save > STATE_SAVE_EVERY_S:
            save_state(state, feeder)
            last_state_save = time_mod.monotonic()

        if not in_session_window(cfg, now_ist()):
            _sleep(OFF_SESSION_SLEEP_S, stop_flag)
            continue

        try:
            snaps = client.quotes(apx_symbols)
            error_streak = 0
        except Exception as e:
            error_streak += 1
            if error_streak in (1, 10) or error_streak % 100 == 0:
                log.warning("Quote poll failed (streak %d): %s", error_streak, e)
            _sleep(min(poll_s * error_streak, 30.0), stop_flag)
            continue

        received = now_ist()
        for snap in snaps:
            handle(builder.on_snapshot(snap, at=received))

        elapsed = time_mod.monotonic() - tick_start
        if elapsed < poll_s:
            _sleep(poll_s - elapsed, stop_flag)

    feeder.feed(builder.flush())
    feeder.retry_pending(force=True)
    if not save_state(state, feeder):
        log.warning("%d rows never reached AmiBroker - resume point not advanced; "
                    "the next start re-fetches them.", feeder.pending_count)
    log.info("Live loop stopped.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Accelpix -> AmiBroker data bridge")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--dry-run", action="store_true",
                        help="Never touch AmiBroker; write CSVs only")
    parser.add_argument("--backfill-only", action="store_true",
                        help="Run historical backfill/gap-fill and exit")
    parser.add_argument("--no-backfill", action="store_true",
                        help="Skip backfill and go straight to the live loop")
    parser.add_argument("--duration", type=float, default=None,
                        help="Stop the live loop after N seconds (testing)")
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as e:
        print(f"Config error: {e}", file=sys.stderr)
        return 2
    setup_logging(cfg)

    feeding = cfg.feeder_enabled and not args.dry_run
    if cfg.feeder_enabled and args.dry_run:
        log.info("--dry-run: AmiBroker feeding disabled for this run.")

    try:
        feeder = AbFeeder(cfg.symbols, cfg.out_path, feeding,
                          cfg.amibroker_formats_dir, cfg.amibroker_database)
    except (OSError, ValueError) as e:
        log.error("Cannot set up the AmiBroker feeder: %s", e)
        return 2

    client = AccelpixClient(cfg.api_base_url, cfg.api_key, cfg.http_timeout_ms)
    history_client = AccelpixClient(cfg.api_base_url, cfg.api_key, cfg.http_timeout_ms)
    # Without feeding nothing reaches AmiBroker, so the resume point must not move.
    state = BackfillState(cfg.state_path, persist=feeding)

    stop_flag = {"stop": False}

    def request_stop(signum, frame):
        log.info("Shutdown requested.")
        stop_flag["stop"] = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        failed: list[str] = []
        if not args.no_backfill:
            n, failed = run_backfill(client, feeder, state, cfg.symbols,
                                     cfg.backfill_days, cfg.bar_interval_min,
                                     cfg.session_start, cfg.session_end,
                                     should_stop=lambda: stop_flag["stop"])
            log.info("Backfill complete: %d bars.", n)

        if args.backfill_only:
            ok = not failed
            if failed:
                log.error("Backfill failed for: %s", ", ".join(failed))
            feeder.retry_pending(force=True)
            if not save_state(state, feeder):
                log.error("%d rows could not be imported into AmiBroker - resume "
                          "point not advanced; fix the problem above and run again.",
                          feeder.pending_count)
                ok = False
            return 0 if ok else 1

        save_state(state, feeder)

        worker = HistoryWorker(
            history_client,
            functools.partial(fetch_backfill_bars,
                              backfill_days=cfg.backfill_days,
                              resolution_min=cfg.bar_interval_min,
                              session_start=cfg.session_start,
                              session_end=cfg.session_end,
                              closed_only=True),
            resolution_min=cfg.bar_interval_min)
        if failed and not stop_flag["stop"]:
            log.error("Backfill failed for %s - going live anyway; it is retried "
                      "in the background until it succeeds.", ", ".join(failed))
            for sym in failed:
                # Freeze the resume point so live bars cannot hide the gap.
                state.hold(sym)
                worker.request_backfill(sym, state.last_bar(sym))
        worker.start()
        try:
            live_loop(cfg, client, feeder, state, worker, args.duration, stop_flag)
        finally:
            worker.stop()
        return 0
    finally:
        client.close()
        history_client.close()


if __name__ == "__main__":
    sys.exit(main())
