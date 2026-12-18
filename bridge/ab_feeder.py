"""Delivers bars to AmiBroker via CSV + OLE automation ASCII import.

Modes:
- dry-run / feeder_enabled=false : bars are appended to out/<date>_bars.csv only.
  Safe to run anywhere — no COM, pywin32 not even imported.
- feeder_enabled=true            : each batch is written to a temp CSV and pushed
  into the running AmiBroker via Broker.Application.Import + RefreshAll.

AmiBroker notes:
- Import(0, file, format) uses a .format definition looked up in the AmiBroker
  Formats directory; install_format_file() copies ours there once.
- Re-importing a row with the same Ticker+Date+Time overwrites that bar, which
  is how the forming bar updates in place.
- AmiBroker must be running with a *local* database loaded (no data plugin).

Safety and resilience:
- Imports go into whatever database AmiBroker has open, so before every import
  the loaded database is compared with `amibroker_database` from config.json.
  On a mismatch nothing is imported.
- The bridge only attaches to an AmiBroker that is already running; it never
  lets COM launch a (hidden) instance of its own.
- feed() never raises because of AmiBroker. When AmiBroker is closed, busy
  (modal dialog, long scan), restarted or on the wrong database, rows are kept
  in memory - latest version per bar - and delivered once it is reachable
  again. `pending_count` tells the caller whether everything has arrived.
"""

from __future__ import annotations

import logging
import ntpath
import shutil
import subprocess
import time as time_mod
from datetime import datetime
from pathlib import Path

from .bar_builder import Bar

log = logging.getLogger(__name__)

FORMAT_FILE_NAME = "accelpix.format"
AMIBROKER_EXE = "Broker.exe"
RETRY_INTERVAL_S = 5.0     # pause between delivery attempts while AmiBroker is unavailable
WARN_EVERY_S = 60.0        # repeat the "still unavailable" warning this often


class FeederError(RuntimeError):
    """AmiBroker cannot be fed right now (not running, wrong database)."""


def csv_row(bar: Bar, ab_ticker: str) -> str:
    return (f"{ab_ticker},{bar.start:%Y-%m-%d},{bar.start:%H:%M:%S},"
            f"{bar.open:.2f},{bar.high:.2f},{bar.low:.2f},{bar.close:.2f},"
            f"{bar.volume},{bar.oi}")


def _row_key(row: str) -> str:
    """Ticker,Date,Time - identifies the bar a CSV row writes to."""
    return ",".join(row.split(",", 3)[:3])


def _norm_db_path(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(str(path).strip()))


class AbFeeder:
    def __init__(self, symbol_map: dict[str, str], out_dir: Path,
                 feeder_enabled: bool, formats_dir: str,
                 expected_database: str = "",
                 retry_interval_s: float = RETRY_INTERVAL_S):
        self.symbol_map = symbol_map
        self.out_dir = out_dir
        self.feeder_enabled = feeder_enabled
        self.formats_dir = Path(formats_dir)
        self.expected_database = expected_database
        self.retry_interval_s = retry_interval_s

        self._ab = None
        self._pending: dict[str, str] = {}     # bar key -> latest undelivered row
        self._retry_at = 0.0                   # monotonic; no attempts before this
        self._down_since: float | None = None
        self._last_warn = 0.0

        self.out_dir.mkdir(parents=True, exist_ok=True)
        if self.feeder_enabled:
            if not self.expected_database.strip():
                raise ValueError(
                    "feeder_enabled is true but amibroker_database is not set in "
                    "config.json. Set it to the folder of the AmiBroker database "
                    "this bridge may write to (AmiBroker: File -> Database "
                    "Settings shows the path).")
            self._install_format_file()
            # Connect now so a closed AmiBroker / wrong database shows up at
            # startup. Failure is not fatal: rows are buffered until it works.
            self._deliver()

    @property
    def pending_count(self) -> int:
        """Rows accepted but not yet imported into AmiBroker."""
        return len(self._pending)

    # ── setup ─────────────────────────────────────────────────────────────────

    def _install_format_file(self) -> None:
        src = Path(__file__).resolve().parents[1] / "formats" / FORMAT_FILE_NAME
        dst = self.formats_dir / FORMAT_FILE_NAME
        if not self.formats_dir.exists():
            raise FileNotFoundError(
                f"AmiBroker Formats directory not found: {self.formats_dir} "
                "(set amibroker_formats_dir in config.json)")
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)
            log.info("Installed %s into %s", FORMAT_FILE_NAME, self.formats_dir)

    def _process_running(self) -> bool:
        """True when an AmiBroker process exists. Dispatch() on its own would
        start a hidden AmiBroker with whatever database it opens by default."""
        try:
            out = subprocess.run(
                ["tasklist", "/FI", f"IMAGENAME eq {AMIBROKER_EXE}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError) as e:
            # Cannot tell - carry on; the database check still guards imports.
            log.debug("tasklist failed (%s) - assuming AmiBroker is running", e)
            return True
        return AMIBROKER_EXE.lower() in out.lower()

    def _dispatch(self):
        import win32com.client  # lazy: only needed when actually feeding
        return win32com.client.Dispatch("Broker.Application")

    def _ensure_connected(self) -> None:
        if self._ab is not None:
            return
        if not self._process_running():
            raise FeederError("AmiBroker is not running")
        self._ab = self._dispatch()
        log.info("Connected to AmiBroker (database: %s)", self._ab.DatabasePath)

    def _check_database(self) -> None:
        loaded = str(self._ab.DatabasePath)
        if _norm_db_path(loaded) != _norm_db_path(self.expected_database):
            raise FeederError(
                f"AmiBroker has database '{loaded}' loaded, expected "
                f"'{self.expected_database}' - nothing imported")

    # ── feeding ───────────────────────────────────────────────────────────────

    def feed(self, bars: list[Bar]) -> bool:
        """Deliver a batch of bars: always logged to the daily CSV; pushed into
        AmiBroker when feeding is enabled. Returns False when the rows are
        buffered because AmiBroker is unavailable."""
        if not bars:
            return True
        return self.feed_rows(
            [csv_row(b, self.symbol_map.get(b.symbol, b.symbol)) for b in bars])

    def feed_rows(self, rows: list[str]) -> bool:
        """Deliver pre-built CSV rows (used by backfill and reconciliation)."""
        if not rows:
            return True
        self._append_daily_csv(rows)
        if not self.feeder_enabled:
            return True
        for row in rows:
            self._pending[_row_key(row)] = row
        return self._deliver()

    def retry_pending(self, force: bool = False) -> bool:
        """Try again to deliver buffered rows. `force` ignores the pause
        between attempts. Returns True when nothing is left pending."""
        if not self.feeder_enabled or not self._pending:
            return True
        return self._deliver(force)

    # ── internals ─────────────────────────────────────────────────────────────

    def _append_daily_csv(self, rows: list[str]) -> None:
        path = self.out_dir / f"{datetime.now():%Y%m%d}_bars.csv"
        with path.open("a", encoding="ascii", newline="") as f:
            f.write("\n".join(rows) + "\n")

    def _deliver(self, force: bool = False) -> bool:
        if not force and time_mod.monotonic() < self._retry_at:
            return False
        n = len(self._pending)
        try:
            self._ensure_connected()
            self._check_database()
            if n:
                self._import_into_amibroker(list(self._pending.values()))
                self._pending.clear()
        except FeederError as e:
            self._on_failure(str(e))
            return False
        except Exception as e:  # COM: AmiBroker closed, busy, restarted ...
            self._ab = None     # stale reference - reconnect on the next attempt
            self._on_failure(f"{type(e).__name__}: {e}")
            return False
        if self._down_since is not None:
            log.info("AmiBroker feed restored - delivered %d buffered rows", n)
            self._down_since = None
        return True

    def _on_failure(self, reason: str) -> None:
        now = time_mod.monotonic()
        self._retry_at = now + self.retry_interval_s
        if self._down_since is None:
            self._down_since = now
            self._last_warn = now
            log.warning("AmiBroker feed unavailable: %s. Buffering bars, "
                        "retrying every %.0fs.", reason, self.retry_interval_s)
        elif now - self._last_warn >= WARN_EVERY_S:
            self._last_warn = now
            log.warning("AmiBroker feed still unavailable (%d rows buffered): %s",
                        len(self._pending), reason)

    def _import_into_amibroker(self, rows: list[str]) -> None:
        tmp = self.out_dir / "_import.csv"
        tmp.write_text("\n".join(rows) + "\n", encoding="ascii")
        # 0 = silent import; format file resolved from AmiBroker's Formats dir
        self._ab.Import(0, str(tmp.resolve()), FORMAT_FILE_NAME)
        self._ab.RefreshAll()
