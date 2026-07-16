# accelpix-ab-bridge

Feeds **AmiBroker** with realtime + historical NSE bars from the **Accelpix REST
API** — a plugin-free replacement for the TrueData Velocity data plugin.

```
                 ┌─ startup ── GET intraday history (1-min bars, 45 days / gap) ──┐
Accelpix REST ───┤                                                                ├─► CSV ─► AmiBroker OLE
                 └─ live ───── POST /quote every 1s ─► 1-min bar builder (IST) ───┘   Import + RefreshAll
```

- **Live bars**: the `/quote` snapshot endpoint is polled (default 1s); the
  forming 1-minute bar is re-imported on every update so it "ticks" in the
  chart. Volume = delta of the cumulative day volume.
- **Closed-bar reconciliation**: right after each minute closes, the official
  exchange bar is fetched from the history endpoint and re-imported, so any
  polling artifacts are corrected within seconds.
- **Backfill / self-heal**: on every start the bridge imports history from the
  last imported bar (or 45 days on first run). Outages and restarts heal
  automatically.
- All timestamps are IST (exchange time) regardless of the machine timezone.

## Requirements

- Windows with AmiBroker installed (any recent version; tested against 6.x)
- Python 3.10+ (`python --version`)
- An Accelpix REST API key (same one used for the `/api/fda/rest/quote` plan)

## Setup (test machine)

### 1. Clone + install

```
git clone <your-repo-url>
cd accelpix-ab-bridge
pip install -r requirements.txt
```

### 2. Create a local AmiBroker database (one time)

1. AmiBroker → **File → New → Database**
2. Path: e.g. `C:\AmiBroker\Databases\Accelpix` → **Create**
3. Data source: **(local database)** — no plugin
4. Base time interval: **1 Minute**
5. Number of bars: `500000` or more
6. **OK**, then keep this database loaded (File → Database Settings shows it).

### 3. Configure

```
copy config.example.json config.json
```

Edit `config.json`:

| Key | Meaning |
|---|---|
| `api_key` | your Accelpix API token |
| `symbols` | map of Accelpix ticker → AmiBroker ticker. Default `{"NIFTY-1": "NIFTY-I"}` keeps existing NIFTY-I charts/AFL working unchanged |
| `feeder_enabled` | **must be set `true` on the test machine** to actually feed AmiBroker; `false` (default) = CSV output only |
| `amibroker_formats_dir` | AmiBroker's `Formats` folder (default is the x86 install path) |
| `backfill_days` | initial history depth (45) |
| `poll_interval_ms` | quote poll cadence (1000) |
| `volume_mode` | `delta` (cumulative `/quote` volume, default) or `per-bar` |

### 4. First run — history only

Make sure AmiBroker is **running with the Accelpix database loaded**, then:

```
python -m bridge.main --backfill-only
```

Open a `NIFTY-I` 1-minute chart — you should see ~45 days of intraday history.
Switch the chart to hourly to confirm higher-timeframe bars build correctly.

### 5. Live run (market hours)

```
python -m bridge.main
```

The chart updates about once a second. Closed bars are reconciled against
official exchange bars automatically (log lines show `[reconciled]`).

Stop with `Ctrl+C`. Restart any time — the gap since the last run is
backfilled automatically on startup.

## Run modes

| Command | Effect |
|---|---|
| `python -m bridge.main` | backfill/gap-fill, then live feed |
| `python -m bridge.main --backfill-only` | seed or heal history, exit |
| `python -m bridge.main --dry-run` | never touches AmiBroker (CSV in `out/` only) — safe anywhere |
| `python -m bridge.main --no-backfill` | straight to live loop |
| `python -m bridge.main --duration 300` | live loop stops after N seconds (testing) |

## Tests

```
pip install pytest
pytest tests/
```

Pure-Python unit tests for the bar aggregation — no network or AmiBroker needed.

## Verifying data quality

- Compare a day of 1-min bars against a trusted chart (e.g. the TrueData chart
  or broker terminal): OHLC should match exchange bars exactly after
  reconciliation; the forming bar may differ slightly until it closes.
- `out/<date>_bars.csv` contains everything that was imported (audit trail).
- Logs: `logs/bridge.log` (daily rotation, 14 days kept).

## Notes / gotchas

- **TLS**: the Accelpix API server uses a certificate that is not in default
  trust stores; the bridge disables TLS verification for that host (same
  approach as the existing nqTicker integration).
- **Shared API key**: if another process (e.g. nqTicker) polls with the same
  key, that's fine — the token is stateless. Keep `poll_interval_ms` ≥ 1000 to
  stay light.
- **AmiBroker must be running** when `feeder_enabled` is true; the bridge
  attaches to the running instance via COM (`Broker.Application`). Make sure
  the *correct database* is loaded — imports go into whatever database is open.
- The strategy AFL (`ridethetide.afl`) needs ~200 hourly bars of history;
  45 days of backfill covers that with margin.
- Weekly/holiday gaps in history are normal (no bars outside trading sessions).
