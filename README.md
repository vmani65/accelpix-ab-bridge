# nqTicker data plug-in for AmiBroker

A native AmiBroker data plugin that streams NSE data from **nqTicker** into
AmiBroker. It replaces the TrueData Velocity plugin: AmiBroker loads the DLL
at startup and there is nothing else to run.

```
Accelpix API -> nqTicker gateway -> queue -> AmiBroker feed consumer (nqTicker)
                                                    | 127.0.0.1:9193
                                                    v
                          AmiBroker <- NqTicker.dll -> database (stored on disk)
```

- nqTicker is the only data source. The plugin never calls Accelpix.
- The plugin builds 1-minute bars from nqTicker's ticks; AmiBroker stores them
  in its database and builds every other interval from them.
- If nqTicker is running, the plugin streams. If not, it shows red and
  reconnects on its own.

> The Python bridge this repository used to contain is kept under the git tag
> `python-bridge-final`.

## Status

| Part | State |
|---|---|
| Plugin DLL | Built; verified inside AmiBroker 6.40 against nqTicker's feed replaying stored ticks, not yet against a live market |
| AmiBroker feed consumer in nqTicker | Written (nqTicker branch `feature/ab-feed`), not deployed |
| Parallel-run setup | `setup/parallel_instance.py` builds an isolated second AmiBroker at `C:\AmiBrokerNq` |

## How it behaves

**Bars.** A tick carries the last price and the day's cumulative volume. Bar
volume is the change in that number. Bars are built only between 09:15 and
16:00 IST (closing-session trades arrive after the 15:30 close, as in the
TrueData history), and only when the cumulative volume moves, so the stale quotes
nqTicker receives before the open, after the close and on holidays never
create or change a bar. All times are IST regardless of the machine's time zone.

**Continuity.** The first time AmiBroker asks for a symbol, the plugin notes
the last bar the database already holds and asks nqTicker to replay every bar
since then. Nothing is written until that replay has arrived, so a gap is
never sealed behind newer bars. After a lost connection only the missed part
is replayed. If nqTicker itself was down, nobody has that data and the gap
stays.

**Status light** (AmiBroker's status bar):

| Light | Meaning |
|---|---|
| Green `OK` | Connected to nqTicker and trades are arriving |
| Yellow `IDLE` | Connected, but no trades (market closed or feed idle) |
| Red `DOWN` | nqTicker is not reachable; the plugin keeps retrying |

**Log.** `%LOCALAPPDATA%\NqTickerPlugin\plugin.log` records connections and
replays, never individual ticks.

## Requirements

- AmiBroker 32-bit, version 5.30 or later (developed against 6.40).
- A database with base time interval **1 minute**, data source
  **nqTicker data plug-in**, and **local data storage enabled**.
- nqTicker running on the same machine with its AmiBroker feed consumer.

## Configuration

None is needed. Defaults: feed at `127.0.0.1:9193`, AmiBroker ticker `NIFTY_I`
fed from nqTicker symbol `NIFTY-1`. To change them, put `NqTicker.ini` next to
the DLL in AmiBroker's `Plugins` folder; it is read when a database is loaded.

```ini
[feed]
host=127.0.0.1
port=9193

[symbols]
; AmiBroker ticker = nqTicker symbol
NIFTY_I=NIFTY-1
```

## Build

Needs Visual Studio Build Tools with the C++ workload.

```
build.bat
```

This runs the logic tests, then produces `build\NqTicker.dll` (32-bit, no
runtime dependencies) and `build\host.exe`.

## Layout

| Path | Purpose |
|---|---|
| `plugin/plugin.cpp` | The functions AmiBroker calls; ties the parts together |
| `plugin/bars.*` | Ticks and replayed bars to 1-minute bars |
| `plugin/quotes.*` | Merging bars into AmiBroker's quotation array |
| `plugin/protocol.*` | The text protocol spoken with nqTicker (documented in `protocol.h`) |
| `plugin/feed_client.*` | TCP connection with automatic reconnect |
| `plugin/log.*` | Log file |
| `plugin/adk/` | AmiBroker's plugin interface headers, unmodified |
| `tests/test_logic.cpp` | Tests for bars, merging and protocol; run by `build.bat` |
| `tests/host.cpp` | Stand-in for AmiBroker that loads the DLL and drives it |
| `tests/feed_sim.py` | Stand-in for nqTicker's feed with a simulated market clock |
| `setup/parallel_instance.py` | Copies AmiBroker to `C:\AmiBrokerNq` with only this plugin, its own database and log-only formulas |

## Testing without AmiBroker or a live market

```
python tests\feed_sim.py --start 2026-12-21T09:14:40 --speed 20
build\host.exe build\NqTicker.dll 20
```

The simulator plays a trading session 20 times faster than real time, starting
just before the open. The host prints the status light and each change to the
newest bar, then every bar it ended up with.
