"""Entry point for the Accelpix -> AmiBroker bridge.

Usage:
  python -m bridge.main                    # backfill + live feed (per config.json)
  python -m bridge.main --backfill-only    # seed/heal history, then exit
  python -m bridge.main --dry-run          # never touches AmiBroker; CSV output only
  python -m bridge.main --duration 300     # stop the live loop after N seconds
  python -m bridge.main --config path.json # non-default config location

Safety: AmiBroker is contacted only when config.json has "feeder_enabled": true
AND --dry-run is not passed. Everything else runs standalone.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import signal
import sys
import time as time_mod
from datetime import datetime, timedelta

from .accelpix_client import AccelpixClient
from .ab_feeder import AbFeeder
from .backfill import BackfillState, reconcile_closed_bar, run_backfill
from .bar_builder import BarBuilder, now_ist
from .config import Config, load_config

log = logging.getLogger("bridge")

OFF_SESSION_SLEEP_S = 30.0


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
    """True when inside session hours (with a small margin either side)."""
    start = (datetime.combine(now.date(), cfg.session_start)
             - timedelta(minutes=margin_min)).time()
    end = (datetime.combine(now.date(), cfg.session_end)
           + timedelta(minutes=margin_min)).time()
    return start <= now.time() <= end


def live_loop(cfg: Config, client: AccelpixClient, feeder: AbFeeder,
              state: BackfillState, duration_s: float | None,
              stop_flag: dict) -> None:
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

    log.info("Live loop started: symbols=%s poll=%.2fs feeder_enabled=%s",
             apx_symbols, poll_s, feeder.feeder_enabled)

    while not stop_flag["stop"]:
        if duration_s is not None and time_mod.monotonic() - started >= duration_s:
            log.info("Duration limit reached - stopping live loop.")
            break

        now = now_ist()
        if not in_session_window(cfg, now):
            time_mod.sleep(OFF_SESSION_SLEEP_S)
            continue

        tick_start = time_mod.monotonic()
        try:
            snaps = client.quotes(apx_symbols)
            error_streak = 0
        except Exception as e:
            error_streak += 1
            if error_streak in (1, 10) or error_streak % 100 == 0:
                log.warning("Quote poll failed (streak %d): %s", error_streak, e)
            time_mod.sleep(min(poll_s * error_streak, 30.0))
            continue

        for snap in snaps:
            bars = builder.on_snapshot(snap, at=now)
            feeder.feed(bars)
            for bar in bars:
                if not bar.final:
                    continue
                state.record(bar.symbol, bar.start)
                if cfg.reconcile_closed_bars:
                    ab_ticker = cfg.symbols.get(bar.symbol, bar.symbol)
                    ok = reconcile_closed_bar(client, feeder, state, bar.symbol,
                                              ab_ticker, bar.start,
                                              cfg.bar_interval_min)
                    log.info("[%s] bar %s closed (o=%.2f h=%.2f l=%.2f c=%.2f v=%d)%s",
                             bar.symbol, bar.start.strftime("%H:%M"), bar.open,
                             bar.high, bar.low, bar.close, bar.volume,
                             " [reconciled]" if ok else "")
                else:
                    log.info("[%s] bar %s closed (c=%.2f v=%d)", bar.symbol,
                             bar.start.strftime("%H:%M"), bar.close, bar.volume)

        if time_mod.monotonic() - last_state_save > 60:
            state.save()
            last_state_save = time_mod.monotonic()

        elapsed = time_mod.monotonic() - tick_start
        if elapsed < poll_s:
            time_mod.sleep(poll_s - elapsed)

    feeder.feed(builder.flush())
    state.save()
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

    cfg = load_config(args.config)
    setup_logging(cfg)

    feeding = cfg.feeder_enabled and not args.dry_run
    if cfg.feeder_enabled and args.dry_run:
        log.info("--dry-run: AmiBroker feeding disabled for this run.")

    client = AccelpixClient(cfg.api_base_url, cfg.api_key, cfg.http_timeout_ms)
    feeder = AbFeeder(cfg.symbols, cfg.out_path, feeding, cfg.amibroker_formats_dir)
    state = BackfillState(cfg.state_path)

    stop_flag = {"stop": False}

    def request_stop(signum, frame):
        log.info("Shutdown requested.")
        stop_flag["stop"] = True

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        if not args.no_backfill:
            n = run_backfill(client, feeder, state, cfg.symbols,
                             cfg.backfill_days, cfg.bar_interval_min,
                             cfg.session_start, cfg.session_end)
            log.info("Backfill complete: %d bars.", n)
        if args.backfill_only:
            return 0
        live_loop(cfg, client, feeder, state, args.duration, stop_flag)
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
