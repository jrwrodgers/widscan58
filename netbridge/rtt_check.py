#!/usr/bin/env python3
"""Measure node-protocol round trips through a network bridge. GPL-3.0-or-later.

Connects as RotorHazard would (TCP_NODELAY on) and times:
  1. READ_REVISION_CODE (0x22) request/reply pairs;
  2. full polling loops as RotorHazard's update() does them: per seat, select it
     (WRITE_CURNODE_INDEX + READ_CURNODE_INDEX), READ_LAP_PASS_STATS,
     READ_LAP_EXTREMUMS. Without TCP_NODELAY (--nagle) the reply-less select
     shows the Nagle stall.

Don't run it while RotorHazard is connected: it takes over the link.

    python rtt_check.py socket://127.0.0.1:2217 [-n 500] [--loops 50]
"""
import argparse
import socket
import statistics
import sys
import time
from urllib.parse import urlsplit


def checksum(data):
    return sum(data) & 0xFF


class Link:
    def __init__(self, url, nagle):
        parts = urlsplit(url)
        if parts.scheme != "socket" or not parts.hostname or not parts.port:
            sys.exit("expected socket://host:port")
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=2.0)
        if not nagle:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.25)  # as RotorHazard's serial timeout

    def write(self, data):
        self.sock.sendall(bytes(data))

    def read_cmd(self, cmd, size):
        """Sends a read command; returns the data (checked), or None on timeout/bad checksum."""
        self.write([cmd])
        buf = b""
        try:
            while len(buf) < size + 1:
                chunk = self.sock.recv(size + 1 - len(buf))
                if not chunk:
                    sys.exit("connection closed by the bridge")
                buf += chunk
        except socket.timeout:
            return None
        if checksum(buf[:-1]) != buf[-1]:
            return None
        return buf[:-1]

    def write_cmd(self, cmd, data):
        self.write([cmd] + list(data) + [checksum(data)])


def pct(values, p):
    values = sorted(values)
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))]


def report(name, ms):
    print(f"{name}: n={len(ms)}  min {min(ms):.2f}  median {statistics.median(ms):.2f}  "
          f"p99 {pct(ms, 99):.2f}  max {max(ms):.2f} ms")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("-n", type=int, default=500, help="READ_REVISION_CODE round trips")
    ap.add_argument("--loops", type=int, default=50, help="full polling loops")
    ap.add_argument("--nagle", action="store_true", help="leave Nagle's algorithm on (to see the stall)")
    args = ap.parse_args()

    link = Link(args.url, args.nagle)
    time.sleep(0.2)  # let the bridge hand us the link

    rev = link.read_cmd(0x22, 2)
    if rev is None or rev[0] != 0x25:
        sys.exit(f"no RotorHazard node answering (got {rev!r}); is the C5 in RotorHazard mode?")
    seats = link.read_cmd(0x39, 1)
    seats = seats[0] if seats else 1
    print(f"node API level {rev[1]}, {seats} seats")

    rtts, errors = [], 0
    for _ in range(args.n):
        t0 = time.perf_counter()
        ok = link.read_cmd(0x22, 2) is not None
        dt = (time.perf_counter() - t0) * 1000
        if ok:
            rtts.append(dt)
        else:
            errors += 1
    report("READ_REVISION_CODE round trip", rtts)

    loops = []
    for _ in range(args.loops):
        t0 = time.perf_counter()
        for seat in range(seats):
            link.write_cmd(0x7A, [seat])
            cur = link.read_cmd(0x3A, 1)
            if cur is None or cur[0] != seat:
                errors += 1
            if link.read_cmd(0x0D, 8) is None:
                errors += 1
            if link.read_cmd(0x0E, 8) is None:
                errors += 1
        loops.append((time.perf_counter() - t0) * 1000)
    report(f"polling loop, {seats} seats", loops)
    print(f"errors: {errors}")


if __name__ == "__main__":
    main()
