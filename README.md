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
- **Closed-bar reconciliation**: a few seconds after each minute closes, the
  official exchange bar is fetched from the history endpoint and re-imported,
  so polling artifacts are corrected. This runs on a background thread (it
  never delays a poll) and is retried for several minutes if the bar is not
  published yet.
- **Backfill / self-heal**: on every start the bridge re-imports history from
  the session start of the last imported day (or 45 days on first run).
  Outages, restarts and any bar that was never reconciled heal automatically.
- **Idle feed guard**: outside trading (before the open, after the close,
  holidays) `/quote` keeps returning the last trade. Those snapshots are
  ignored, so an old bar is never overwritten.
- **Keeps running**: API errors and AmiBroker being closed, busy or restarted
  do not stop the bridge. Bars are buffered and delivered when AmiBroker is
  back; a failed startup backfill is retried in the background.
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
| `amibroker_database` | **required when `feeder_enabled` is true**: folder of the database created in step 2 (File → Database Settings shows it). The bridge imports only while AmiBroker has exactly this database loaded |
| `skip_weekends` | `true` (default) = no polling on Saturday/Sunday; set `false` for a special weekend session |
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

The chart updates about once a second. Each minute logs a `closed` line and,
a few seconds later, a `[reconciled]` line once the official exchange bar has
replaced the locally built one.

It is fine to start the bridge before the market opens and leave it running:
nothing is imported until the first trade of the session.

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

Pure-Python tests for the bar aggregation, the AmiBroker guard/buffering, the
background history worker and the live loop — AmiBroker and the API are faked,
so no network or AmiBroker is needed.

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
  attaches to the running instance via COM (`Broker.Application`) and never
  starts AmiBroker itself. Imports go into whatever database is open, so the
  bridge checks it against `amibroker_database` before every import. If
  AmiBroker is closed, busy, or has another database loaded, the log shows
  `AmiBroker feed unavailable: ...`, bars are buffered in memory and delivered
  as soon as the right database is reachable again.
- **Resume point** (`state.json`) only advances for bars that really reached
  AmiBroker. `--dry-run` and `feeder_enabled: false` never change it.
- The strategy AFL (`ridethetide.afl`) needs ~200 hourly bars of history;
  45 days of backfill covers that with margin.
- Weekly/holiday gaps in history are normal (no bars outside trading sessions).
