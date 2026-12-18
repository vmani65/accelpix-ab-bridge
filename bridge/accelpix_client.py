"""Thin client for the Accelpix REST API.

Endpoints (verified against the live nqTicker integration and Accelpix docs,
https://support.accelpix.com/portal/en/kb/articles/pix-apis-realtime-and-historical-data-in-rest):

  quote     POST {base}/api/fda/rest/quote?api_token=KEY          body: ["NIFTY-1", ...]
  intraday  GET  {base}/api/fda/rest/{tkr}/{yyyyMMdd}/{yyyyMMdd}/{res}?api_token=KEY
  intra-rng GET  {base}/api/fda/rest/{tkr}/{yyyyMMdd HH:mm:ss}/{yyyyMMdd HH:mm:ss}/{res}?api_token=KEY

The Accelpix server certificate is not in the default trust stores (nqTicker
uses a trust-all SSL context for the same reason), so verification is disabled
and the urllib3 warning suppressed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import quote as urlquote

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    """One symbol's realtime snapshot from the /quote endpoint."""
    symbol: str
    ltp: float
    open: float
    high: float
    low: float
    prev_close: float
    volume: int        # cumulative day volume
    oi: int
    exchange_time: datetime | None   # naive IST wall-clock, if the API sent one


@dataclass
class HistoryBar:
    """One OHLCV bar from the intraday history endpoints."""
    symbol: str
    start: datetime    # naive IST bar-start time
    open: float
    high: float
    low: float
    close: float
    volume: int        # per-bar volume
    oi: int


def describe_error(exc: BaseException) -> str:
    """Short error text that is safe to log. requests' own messages embed the
    full URL, which carries the API token."""
    resp = getattr(exc, "response", None)
    if resp is not None:
        return f"HTTP {resp.status_code}"
    return type(exc).__name__


def _parse_exchange_time(q: dict) -> datetime | None:
    """Exchange timestamp from the `tradedate`/`tradetime` fields (IST wall
    clock, e.g. "20260716" / "13:44:15"). The `tm` field is NOT usable — the
    live API returns a bogus value there (a 2016-era epoch)."""
    td, tt = q.get("tradedate"), q.get("tradetime")
    if not td or not tt:
        return None
    try:
        return datetime.strptime(f"{td} {tt}", "%Y%m%d %H:%M:%S")
    except ValueError:
        return None


class AccelpixClient:
    def __init__(self, base_url: str, api_key: str, timeout_ms: int = 5000):
        self._base = base_url.rstrip("/")
        self._token = urlquote(api_key, safe="")
        self._timeout = timeout_ms / 1000.0
        self._session = requests.Session()
        self._session.verify = False

    def close(self) -> None:
        self._session.close()

    # ── realtime ──────────────────────────────────────────────────────────────

    def quotes(self, symbols: list[str]) -> list[Snapshot]:
        """Snapshot quotes for the given Accelpix tickers. Returns [] when the
        API has nothing (normal outside market hours)."""
        url = f"{self._base}/api/fda/rest/quote?api_token={self._token}"
        resp = self._session.post(url, json=symbols, timeout=self._timeout)
        resp.raise_for_status()
        data = resp.json() or []
        out = []
        for q in data:
            out.append(Snapshot(
                symbol=q.get("tkr", ""),
                ltp=float(q.get("pr") or 0),
                open=float(q.get("op") or 0),
                high=float(q.get("hp") or 0),
                low=float(q.get("lp") or 0),
                prev_close=float(q.get("cp") or 0),
                volume=int(q.get("vol") or 0),
                oi=int(q.get("oi") or 0),
                exchange_time=_parse_exchange_time(q),
            ))
        return out

    # ── history ───────────────────────────────────────────────────────────────

    def intraday_history(self, symbol: str, start: date, end: date,
                         resolution_min: int = 1) -> list[HistoryBar]:
        """Closed intraday bars for [start, end] (dates inclusive)."""
        url = (f"{self._base}/api/fda/rest/{urlquote(symbol, safe='')}/"
               f"{start:%Y%m%d}/{end:%Y%m%d}/{resolution_min}"
               f"?api_token={self._token}")
        return self._fetch_bars(url, symbol)

    def intraday_range(self, symbol: str, start: datetime, end: datetime,
                       resolution_min: int = 1,
                       timeout_s: float | None = None) -> list[HistoryBar]:
        """Intraday bars for a datetime range (used for today/gap-fill and
        closed-bar reconciliation). `timeout_s` overrides the default history
        timeout."""
        fmt = "%Y%m%d %H:%M:%S"
        url = (f"{self._base}/api/fda/rest/{urlquote(symbol, safe='')}/"
               f"{urlquote(start.strftime(fmt))}/{urlquote(end.strftime(fmt))}/"
               f"{resolution_min}?api_token={self._token}")
        return self._fetch_bars(url, symbol)

    def _fetch_bars(self, url: str, symbol: str) -> list[HistoryBar]:
        resp = self._session.get(url, timeout=max(self._timeout, 30.0))
        resp.raise_for_status()
        data = resp.json() or []
        bars = []
        for b in data:
            td = b.get("td")
            if not td:
                continue
            try:
                start_dt = datetime.fromisoformat(str(td).replace("T", " "))
            except ValueError:
                log.warning("Unparseable bar timestamp %r for %s - skipped", td, symbol)
                continue
            bars.append(HistoryBar(
                symbol=b.get("tkr", symbol) or symbol,
                start=start_dt,
                open=float(b.get("op") or 0),
                high=float(b.get("hp") or 0),
                low=float(b.get("lp") or 0),
                close=float(b.get("cp") or 0),
                volume=int(b.get("vol") or 0),
                oi=int(b.get("oi") or 0),
            ))
        bars.sort(key=lambda b: b.start)
        return bars
