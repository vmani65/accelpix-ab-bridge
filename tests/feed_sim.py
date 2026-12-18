"""Stand-in for nqTicker's AmiBroker feed, for testing the plugin without
nqTicker or a live market. Speaks the protocol in plugin/protocol.h.

    python tests/feed_sim.py [--start 2026-12-21T09:14:40] [--speed 20] [--port 9193]

A simulated clock starts at --start (IST) and runs --speed times faster than
real time. Before 09:15 the feed repeats a stale quote, as the real one does;
from 09:15 it produces a tick every 250 simulated milliseconds.
"""

import argparse
import datetime as dt
import random
import socket
import threading
import time

IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
SYMBOL = "NIFTY-1"
TICK_MS = 250
MINUTE_MS = 60_000

lock = threading.Lock()
ticks = []          # (ms, ltp, cum_volume, oi) of every tick so far
subscribers = []    # sockets that have sent their first S request


def in_session(ms):
    t = dt.datetime.fromtimestamp(ms / 1000, IST).time()
    return dt.time(9, 15) <= t < dt.time(15, 30)


def replay_bars(since_ms):
    """1-minute bars built from the tick history, current minute included."""
    bars = {}
    prev_cum = None
    for ms, ltp, cum, oi in ticks:
        if prev_cum is None or cum < prev_cum:
            base = 0 if in_session(ms) else cum     # count restarts at the open
        else:
            base = prev_cum
        changed = cum != prev_cum
        prev_cum = cum
        if not changed or not in_session(ms):
            continue
        start = ms - ms % MINUTE_MS
        b = bars.get(start)
        if b is None:
            bars[start] = [ltp, ltp, ltp, ltp, cum - base, cum, oi]
        else:
            b[1] = max(b[1], ltp)
            b[2] = min(b[2], ltp)
            b[3] = ltp
            b[4] += cum - base
            b[5] = cum
            b[6] = oi
    return [(s, *b) for s, b in sorted(bars.items()) if s >= since_ms]


def serve_client(conn):
    conn.settimeout(2.0)
    buf = b""
    try:
        while True:
            try:
                data = conn.recv(4096)
            except socket.timeout:
                conn.sendall(b"H\n")
                continue
            if not data:
                return
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                parts = line.decode().strip().split(",")
                if len(parts) == 3 and parts[0] == "S" and parts[1] == SYMBOL:
                    since = int(parts[2])
                    with lock:   # no tick can slip between the replay and going live
                        bars = replay_bars(since)
                        out = "".join(
                            f"B,{SYMBOL},{s},{o:.2f},{h:.2f},{l:.2f},{c:.2f},{v},{cum},{oi}\n"
                            for s, o, h, l, c, v, cum, oi in bars)
                        conn.sendall((out + f"E,{SYMBOL},{since}\n").encode())
                        if conn not in subscribers:
                            subscribers.append(conn)
                    print(f"replayed {len(bars)} bars since {since}")
    except OSError:
        pass
    finally:
        with lock:
            if conn in subscribers:
                subscribers.remove(conn)
        conn.close()
        print("client disconnected")


def generate(start_ms, speed):
    rng = random.Random(7)
    ltp, cum, oi = 25000.0, 5_000_000, 12_000_000
    sim_ms = start_ms
    was_in_session = False
    while True:
        if in_session(sim_ms):
            if not was_in_session:
                cum = 0
                was_in_session = True
            ltp = round(ltp + rng.choice((-1, -0.5, 0, 0.5, 1)) * 0.05 * rng.randint(1, 20), 2)
            cum += rng.randint(1, 30) * 25
            oi += rng.choice((-25, 0, 0, 25))
        else:
            was_in_session = False
        line = f"T,{SYMBOL},{sim_ms},{ltp:.2f},{cum},{oi}\n".encode()
        with lock:
            ticks.append((sim_ms, ltp, cum, oi))
            for conn in list(subscribers):
                try:
                    conn.sendall(line)
                except OSError:
                    subscribers.remove(conn)
        sim_ms += TICK_MS
        time.sleep(TICK_MS / 1000 / speed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-12-21T09:14:40", help="simulated start, IST")
    ap.add_argument("--speed", type=float, default=20.0)
    ap.add_argument("--port", type=int, default=9193)
    args = ap.parse_args()

    start = dt.datetime.fromisoformat(args.start).replace(tzinfo=IST)
    threading.Thread(target=generate, args=(int(start.timestamp() * 1000), args.speed),
                     daemon=True).start()

    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", args.port))
    server.listen()
    print(f"feed simulator on 127.0.0.1:{args.port}, clock from {start} at {args.speed}x")
    while True:
        conn, _ = server.accept()
        print("client connected")
        threading.Thread(target=serve_client, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
