"""Golden-day test: rebuild one day of TrueData's 1-minute candles through
nqTicker's feed and the plugin, and check that AmiBroker ends up with the
same candles.

  golden   save the day's candles from the TrueData database (read-only)
  strip    remove the day from the test database's symbol file (backup kept)
  ticks    turn the golden candles into ticks: a tick database for the
           catch-up path and a CSV for the live path
  compare  compare the day in the test database with the golden candles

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


def read_day(path, day):
    """The day's intraday quotes as (index, 'HH:MM', open, high, low, close, volume, oi)."""
    raw = path.read_bytes()
    count = struct.unpack_from("<I", raw, COUNT_AT)[0]
    rows = []
    for i in range(count):
        date, close, open_, high, low, volume, oi = struct.unpack_from("<Q6f", raw, HEADER + i * QUOTE)
        hi = date >> 32
        ymd = dt.date((hi >> 20) & 4095, (hi >> 16) & 15, (hi >> 11) & 31)
        hour, minute = (hi >> 6) & 31, hi & 63
        if ymd == day and hour < 24:   # hour 31 marks an end-of-day quote
            rows.append((i, f"{hour:02d}:{minute:02d}", open_, high, low, close, volume, oi))
    return raw, count, rows


def golden(day, out):
    _, _, rows = read_day(TRUEDATA_FILE, day)
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date"] + FIELDS)
        for r in rows:
            # repr of a float32 widened to double reads back to the same float32
            w.writerow([day.isoformat(), r[1]] + [repr(x) for x in r[2:]])
    print(f"{len(rows)} candles of {day} saved to {out} ({rows[0][1]} to {rows[-1][1]})")


def strip(day):
    raw, count, rows = read_day(TEST_FILE, day)
    if not rows:
        sys.exit(f"{TEST_FILE} holds no quotes for {day}")
    first, last = rows[0][0], rows[-1][0]
    if last - first + 1 != len(rows):
        sys.exit("the day's quotes are not one contiguous block")
    # Kept outside the database folder, where AmiBroker would take it for a symbol.
    backup = TEST_FILE.parents[3] / (TEST_FILE.name + ".before_strip")
    shutil.copy2(TEST_FILE, backup)
    start, end = HEADER + first * QUOTE, HEADER + (last + 1) * QUOTE
    out = bytearray(raw[:start] + raw[end:])
    struct.pack_into("<I", out, COUNT_AT, count - len(rows))
    TEST_FILE.write_bytes(out)
    print(f"removed {len(rows)} quotes of {day} from {TEST_FILE}; {count - len(rows)} remain; backup {backup}")


def load_golden(path):
    with open(path, newline="") as f:
        return [(r["date"], r["time"]) + tuple(float(r[k]) for k in FIELDS[1:]) for r in csv.DictReader(f)]


def ticks(golden_csv, db_path, csv_path):
    """Per candle: ticks at open, high, low and close, each adding to the day's volume."""
    candles = load_golden(golden_csv)
    day = dt.date.fromisoformat(candles[0][0])
    midnight = int(dt.datetime(day.year, day.month, day.day, tzinfo=IST).timestamp() * 1000)
    # What the feed shows before the open: yesterday's last quote, repeated.
    out = [(midnight + 9 * 3_600_000, candles[0][2], 5_000_000, int(candles[0][7]))]
    cum = 0
    for _, hhmm, open_, high, low, close, volume, oi in candles:
        prices = [open_]
        if high not in (open_, close):
            prices.append(high)
        if low not in (open_, close):
            prices.append(low)
        if close != open_ or len(prices) > 1:
            prices.append(close)
        volume = int(volume)
        if volume < len(prices):
            sys.exit(f"{hhmm}: volume {volume} is too small for {len(prices)} price changes")
        start = midnight + (int(hhmm[:2]) * 60 + int(hhmm[3:])) * 60_000
        for k, price in enumerate(prices):
            share = volume // len(prices) + (volume % len(prices) if k == len(prices) - 1 else 0)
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


def compare(day, golden_csv):
    want = {g[1]: g[2:] for g in load_golden(golden_csv)}
    _, _, rows = read_day(TEST_FILE, day)
    got = {r[1]: r[2:] for r in rows}
    if len(got) != len(rows):
        print(f"DUPLICATES: {len(rows)} quotes for {len(got)} minutes")
    different = 0
    for hhmm in sorted(set(want) | set(got)):
        w, g = want.get(hhmm), got.get(hhmm)
        if w != g:
            different += 1
            if different <= 20:
                print(f"  {hhmm}  golden {w}\n         built  {g}")
    print(f"{day}: golden {len(want)} candles, built {len(got)}, different {different}")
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
