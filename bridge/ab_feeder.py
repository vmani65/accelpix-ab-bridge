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
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path

from .bar_builder import Bar

log = logging.getLogger(__name__)

FORMAT_FILE_NAME = "accelpix.format"


def csv_row(bar: Bar, ab_ticker: str) -> str:
    return (f"{ab_ticker},{bar.start:%Y-%m-%d},{bar.start:%H:%M:%S},"
            f"{bar.open:.2f},{bar.high:.2f},{bar.low:.2f},{bar.close:.2f},"
            f"{bar.volume},{bar.oi}")


class AbFeeder:
    def __init__(self, symbol_map: dict[str, str], out_dir: Path,
                 feeder_enabled: bool, formats_dir: str):
        self.symbol_map = symbol_map
        self.out_dir = out_dir
        self.feeder_enabled = feeder_enabled
        self.formats_dir = Path(formats_dir)
        self._ab = None

        self.out_dir.mkdir(parents=True, exist_ok=True)
        if self.feeder_enabled:
            self._install_format_file()
            self._connect()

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

    def _connect(self) -> None:
        import win32com.client  # lazy: only needed when actually feeding
        self._ab = win32com.client.Dispatch("Broker.Application")
        db = self._ab.DatabasePath
        log.info("Connected to AmiBroker (database: %s)", db)

    # ── feeding ───────────────────────────────────────────────────────────────

    def feed(self, bars: list[Bar]) -> None:
        """Deliver a batch of bars: always logged to the daily CSV; pushed into
        AmiBroker when feeding is enabled."""
        if not bars:
            return
        rows = [csv_row(b, self.symbol_map.get(b.symbol, b.symbol)) for b in bars]
        self._append_daily_csv(rows)
        if self.feeder_enabled:
            self._import_into_amibroker(rows)

    def feed_rows(self, rows: list[str]) -> None:
        """Deliver pre-built CSV rows (used by backfill)."""
        if not rows:
            return
        self._append_daily_csv(rows)
        if self.feeder_enabled:
            self._import_into_amibroker(rows)

    # ── internals ─────────────────────────────────────────────────────────────

    def _append_daily_csv(self, rows: list[str]) -> None:
        path = self.out_dir / f"{datetime.now():%Y%m%d}_bars.csv"
        with path.open("a", encoding="ascii", newline="") as f:
            f.write("\n".join(rows) + "\n")

    def _import_into_amibroker(self, rows: list[str]) -> None:
        tmp = self.out_dir / "_import.csv"
        tmp.write_text("\n".join(rows) + "\n", encoding="ascii")
        # 0 = silent import; format file resolved from AmiBroker's Formats dir
        self._ab.Import(0, str(tmp.resolve()), FORMAT_FILE_NAME)
        self._ab.RefreshAll()
