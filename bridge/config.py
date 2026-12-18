"""Configuration loading for the Accelpix -> AmiBroker bridge.

Reads config.json from the working directory (or a path passed on the CLI).
The committed config.example.json documents every key; copy it to config.json
and fill in the API key. config.json is gitignored.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path


def _parse_hhmm(value: str) -> time:
    hh, mm = value.split(":")
    return time(int(hh), int(mm))


@dataclass
class Config:
    api_base_url: str
    api_key: str
    symbols: dict[str, str]              # accelpix ticker -> amibroker ticker
    poll_interval_ms: int = 1000
    http_timeout_ms: int = 5000
    bar_interval_min: int = 1
    backfill_days: int = 45
    session_start: time = time(9, 15)
    session_end: time = time(15, 30)
    volume_mode: str = "delta"           # "delta" (cumulative snapshots) | "per-bar"
    skip_weekends: bool = True           # no polling on Sat/Sun
    feeder_enabled: bool = False
    amibroker_database: str = ""         # only database the bridge may import into
    amibroker_formats_dir: str = r"C:\Program Files (x86)\AmiBroker\Formats"
    reconcile_closed_bars: bool = True
    out_dir: str = "out"
    log_dir: str = "logs"
    state_file: str = "state.json"
    base_dir: Path = field(default_factory=Path.cwd)

    @property
    def out_path(self) -> Path:
        return self.base_dir / self.out_dir

    @property
    def log_path(self) -> Path:
        return self.base_dir / self.log_dir

    @property
    def state_path(self) -> Path:
        return self.base_dir / self.state_file


def load_config(path: str | Path = "config.json") -> Config:
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(
            f"{path} not found. Copy config.example.json to config.json and set your API key."
        )
    raw = json.loads(path.read_text(encoding="utf-8"))

    required = ("api_base_url", "api_key", "symbols")
    missing = [k for k in required if not raw.get(k)]
    if missing:
        raise ValueError(f"config.json missing required keys: {missing}")
    if "PUT-YOUR" in raw["api_key"]:
        raise ValueError("config.json still has the placeholder API key.")
    if raw.get("volume_mode", "delta") not in ("delta", "per-bar"):
        raise ValueError("volume_mode must be 'delta' or 'per-bar'")

    return Config(
        api_base_url=raw["api_base_url"].rstrip("/"),
        api_key=raw["api_key"],
        symbols=dict(raw["symbols"]),
        poll_interval_ms=int(raw.get("poll_interval_ms", 1000)),
        http_timeout_ms=int(raw.get("http_timeout_ms", 5000)),
        bar_interval_min=int(raw.get("bar_interval_min", 1)),
        backfill_days=int(raw.get("backfill_days", 45)),
        session_start=_parse_hhmm(raw.get("session_start", "09:15")),
        session_end=_parse_hhmm(raw.get("session_end", "15:30")),
        volume_mode=raw.get("volume_mode", "delta"),
        skip_weekends=bool(raw.get("skip_weekends", True)),
        feeder_enabled=bool(raw.get("feeder_enabled", False)),
        amibroker_database=str(raw.get("amibroker_database", "") or ""),
        amibroker_formats_dir=raw.get(
            "amibroker_formats_dir", r"C:\Program Files (x86)\AmiBroker\Formats"
        ),
        reconcile_closed_bars=bool(raw.get("reconcile_closed_bars", True)),
        out_dir=raw.get("out_dir", "out"),
        log_dir=raw.get("log_dir", "logs"),
        state_file=raw.get("state_file", "state.json"),
        base_dir=path.resolve().parent,
    )
