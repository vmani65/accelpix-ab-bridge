"""Golden test: rebuild TrueData's 1-minute candles through nqTicker's feed and
the plugin, and check that AmiBroker ends up with the same candles.

Every command works on all intraday candles from a start date to the end of
the database, so one day or several months are tested the same way.

  golden   save the candles from the TrueData database (read-only)
  strip    remove them from the test database's symbol file (backup kept)
  ticks    turn the golden candles into ticks: a tick database for the
           catch-up path and a CSV for the live path
  compare  compare the test database with the golden candles

AmiBroker must be closed for strip and compare. Typical use:

  python tests\\golden_day.py golden  2026-12-18 build\\golden.csv
  python tests\\golden_day.py strip   2026-12-18
  python tests\\golden_day.py ticks   build\\golden.csv build\\golden_ticks.db build\\golden_ticks.csv
  ... run AmiBroker against a feed serving those ticks, close it ...
  python tests\\golden_day.py compare 2026-12-18 build\\golden.csv
"""
import csv
import datetime as dt
import shutil
import sqlite3
import struct
import sys
from pathlib import Path

TRUEDATA_FILE = Path(r"C:\Program Files (x86)\AmiBroker\Databases\TrueData\n\NIFTY_I")
TEST_FILE = Path(r"C:\AmiBrokerNq\Databases\NqTicker\n\NIFTY_I")
FEED_SYMBOL = "NIFTY-1"

# AmiBroker symbol file: header, quote count at COUNT_AT, 40-byte quotes, trailer.
COUNT_AT, HEADER, QUOTE = 1180, 1184, 40
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
FIELDS = ["time", "open", "high", "low", "close", "volume", "oi"]


def read_from(path, first_day):
    """Intraday quotes on or after first_day as (index, date, 'HH:MM', open, high, low, close, volume, oi)."""
    raw = path.read_bytes()
    count = struct.unpack_from("<I", raw, COUNT_AT)[0]
    rows = []
    for i in range(count):
        date, close, open_, high, low, volume, oi = struct.unpack_from("<Q6f", raw, HEADER + i * QUOTE)
        hi = date >> 32
        ymd = dt.date((hi >> 20) & 4095, (hi >> 16) & 15, (hi >> 11) & 31)
        hour, minute = (hi >> 6) & 31, hi & 63
        if hour < 24 and ymd >= first_day:   # hour 31 marks an end-of-day quote
            rows.append((i, ymd.isoformat(), f"{hour:02d}:{minute:02d}", open_, high, low, close, volume, oi))
    return raw, count, rows


def golden(first_day, out):
    _, _, rows = read_from(TRUEDATA_FILE, first_day)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date"] + FIELDS)
        for r in rows:
            # repr of a float32 widened to double reads back to the same float32
            w.writerow([r[1], r[2]] + [repr(x) for x in r[3:]])
    print(f"{len(rows)} candles on {len({r[1] for r in rows})} days saved to {out} "
          f"({rows[0][1]} {rows[0][2]} to {rows[-1][1]} {rows[-1][2]})")


def strip(first_day):
    raw, count, rows = read_from(TEST_FILE, first_day)
    if not rows:
        sys.exit(f"{TEST_FILE} holds no intraday quotes from {first_day}")
    first, last = rows[0][0], rows[-1][0]
    if last - first + 1 != len(rows) or last != count - 1:
        sys.exit("the quotes to remove are not one block at the end of the file")
    # Kept outside the database folder, where AmiBroker would take it for a symbol.
    backup = TEST_FILE.parents[3] / (TEST_FILE.name + ".before_strip")
    shutil.copy2(TEST_FILE, backup)
    start, end = HEADER + first * QUOTE, HEADER + (last + 1) * QUOTE
    out = bytearray(raw[:start] + raw[end:])
    struct.pack_into("<I", out, COUNT_AT, count - len(rows))
    TEST_FILE.write_bytes(out)
    print(f"removed {len(rows)} quotes from {first_day} on; {count - len(rows)} remain; backup {backup}")


def load_golden(path):
    with open(path, newline="") as f:
        return [(r["date"], r["time"]) + tuple(float(r[k]) for k in FIELDS[1:]) for r in csv.DictReader(f)]


def ticks(golden_csv, db_path, csv_path):
    """Per candle: ticks at open, high, low and close, each adding to the day's volume."""
    candles = load_golden(golden_csv)
    out = []
    day, cum, stale = None, 0, 5_000_000
    for date, hhmm, open_, high, low, close, volume, oi in candles:
        if date != day:
            # What the feed shows before the open: yesterday's last quote, repeated.
            if day is not None:
                stale = cum
            day, cum = date, 0
            d = dt.date.fromisoformat(date)
            midnight = int(dt.datetime(d.year, d.month, d.day, tzinfo=IST).timestamp() * 1000)
            out.append((midnight + 9 * 3_600_000, open_, stale, int(oi)))
        prices = [open_]
        if high not in (open_, close):
            prices.append(high)
        if low not in (open_, close):
            prices.append(low)
        if close != open_ or len(prices) > 1:
            prices.append(close)
        volume = int(volume)
        if volume < len(prices):
            sys.exit(f"{date} {hhmm}: volume {volume} is too small for {len(prices)} price changes")
        start = midnight + (int(hhmm[:2]) * 60 + int(hhmm[3:])) * 60_000
        for k, price in enumerate(prices):
            share = volume // len(prices) + (volume % len(prices) if k == len(prices) - 1 else 0)
            if cum == 0 and share >= stale:
                sys.exit(f"{date}: the first trade does not look like a new day's count")
            cum += share
            out.append((start + 1_000 + k * 14_000, price, cum, int(oi)))

    Path(db_path).unlink(missing_ok=True)
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE nifty_ticks (sym TEXT, ts_ms INTEGER, ltp REAL, vol INTEGER, oi INTEGER)")
    db.execute("CREATE INDEX idx_sym_ts ON nifty_ticks (sym, ts_ms)")
    db.executemany("INSERT INTO nifty_ticks VALUES (?,?,?,?,?)", [(FEED_SYMBOL,) + t for t in out])
    db.commit()
    db.close()
    with open(csv_path, "w", newline="") as f:
        csv.writer(f).writerows((ms, repr(ltp), cum_, oi_) for ms, ltp, cum_, oi_ in out)
    print(f"{len(out)} ticks for {len(candles)} candles written to {db_path} and {csv_path}")


def compare(first_day, golden_csv):
    want = {g[:2]: g[2:] for g in load_golden(golden_csv)}
    _, _, rows = read_from(TEST_FILE, first_day)
    got = {r[1:3]: r[3:] for r in rows}
    if len(got) != len(rows):
        print(f"DUPLICATES: {len(rows)} quotes for {len(got)} minutes")
    different = 0
    for key in sorted(set(want) | set(got)):
        w, g = want.get(key), got.get(key)
        if w != g:
            different += 1
            if different <= 20:
                print(f"  {key[0]} {key[1]}  golden {w}\n                    built  {g}")
    days = len({k[0] for k in want})
    print(f"from {first_day}: golden {len(want)} candles on {days} days, built {len(got)}, different {different}")
    sys.exit(1 if different or len(got) != len(rows) else 0)


def main():
    args = sys.argv[1:]
    if len(args) >= 3 and args[0] == "golden":
        golden(dt.date.fromisoformat(args[1]), args[2])
    elif len(args) == 2 and args[0] == "strip":
        strip(dt.date.fromisoformat(args[1]))
    elif len(args) == 4 and args[0] == "ticks":
        ticks(args[1], args[2], args[3])
    elif len(args) == 3 and args[0] == "compare":
        compare(dt.date.fromisoformat(args[1]), args[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
