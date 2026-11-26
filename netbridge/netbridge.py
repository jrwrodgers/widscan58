#!/usr/bin/env python3
"""TCP <-> USB serial bridge for a Widscan58 C5 node. GPL-3.0-or-later.

Stands in for the ESP32-S3-ETH bridge (docs/NetworkGate.md) on a PC: the C5
is plugged into this machine's USB, and a RotorHazard server (with the
socket:// serial-port patch) connects over TCP:

    "SERIAL_PORTS": ["socket://127.0.0.1:2217"]

Bytes are passed through unchanged, both ways, as soon as they arrive; the
TCP connections have Nagle's algorithm off (TCP_NODELAY).

- The TCP port only accepts connections while the C5's serial port is open,
  so RotorHazard sees the network node appear and disappear with the board,
  as it does for a USB node.
- Any number of TCP clients may connect, but the one that last sent data owns
  the link: its bytes go to the C5 and the C5's bytes go to it, and the
  previous owner is disconnected. A client that only connects and closes (a
  reachability check) never disturbs the owner.
- When the board is unplugged or resets, the bridge drops its clients and
  stops listening, then reopens the port and listens again.

    python netbridge.py                    # first Espressif USB device, port 2217 on all interfaces
    python netbridge.py -p COM7 --listen 127.0.0.1 --tcp-port 2217 --stats 10
"""
import argparse
import os
import socket
import sys
import threading
import time

import serial
from serial.tools import list_ports

ESPRESSIF_VID = 0x303A
KEEPALIVE_IDLE_SECS = 5
KEEPALIVE_INTVL_SECS = 1
KEEPALIVE_COUNT = 3


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def find_port():
    """Returns the device of the only Espressif USB serial port, or exits listing what was found."""
    found = [p for p in list_ports.comports() if p.vid == ESPRESSIF_VID]
    if len(found) == 1:
        return found[0].device
    if not found:
        return None
    sys.exit("several Espressif ports found, pick one with -p: " + ", ".join(p.device for p in found))


def tune_socket(sock):
    """No Nagle delay, and keepalive so a dead client is noticed."""
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    try:
        if hasattr(socket, "TCP_KEEPIDLE"):  # Linux
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, KEEPALIVE_IDLE_SECS)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTVL_SECS)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_COUNT)
        elif hasattr(socket, "SIO_KEEPALIVE_VALS"):  # Windows
            sock.ioctl(socket.SIO_KEEPALIVE_VALS, (1, KEEPALIVE_IDLE_SECS * 1000, KEEPALIVE_INTVL_SECS * 1000))
        elif hasattr(socket, "TCP_KEEPALIVE"):  # macOS
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPALIVE, KEEPALIVE_IDLE_SECS)
    except OSError:
        pass


def hexdump(data):
    return " ".join(f"{b:02X}" for b in data)


class Bridge:
    def __init__(self, args):
        self.args = args
        self.ser = None
        self.ser_lock = threading.Lock()  # serial writes
        self.owner = None  # the client socket that owns the link
        self.owner_lock = threading.Lock()
        self.clients = set()
        self.listener = None
        self.stats = {"to_node": 0, "to_client": 0, "connects": 0, "takeovers": 0, "serial_opens": 0}

    # --- serial side -------------------------------------------------------

    def open_serial(self):
        port = self.args.port or find_port()
        if not port:
            return False
        if "://" in port:  # a pyserial URL, e.g. socket://… to a fake node (testing)
            ser = serial.serial_for_url(port, do_not_open=True)
        else:
            ser = serial.Serial()
            ser.port = port
        ser.baudrate = self.args.baud  # (ignored by USB CDC; matters for a USB-UART adapter)
        ser.timeout = 0.05
        ser.dtr = False  # as RotorHazard opens it; on the C5's USB port this open may reset the board
        ser.rts = False
        try:
            ser.open()
        except (serial.SerialException, OSError) as ex:
            log(f"cannot open {port}: {ex}")
            return False
        if sys.platform.startswith("linux"):
            try:  # leave the tty usable by Chrome's Web Serial afterwards (tools/ttyfix.py)
                sys.path.insert(0, self.args.tools_dir)
                from ttyfix import keep_vmin1
                keep_vmin1(ser)
            except Exception:
                pass
        self.ser = ser
        self.stats["serial_opens"] += 1
        log(f"opened {port}; waiting {self.args.settle:.1f} s for the board")
        time.sleep(self.args.settle)  # a board reset by the open boots in this time
        ser.reset_input_buffer()
        if self.args.rh_mode:
            # the C5 boots in RotorHazard mode, but one that was not reset may be in monitor mode
            ser.write(b"PROTOCOL RH\n")
            time.sleep(0.3)
            reply = ser.read(ser.in_waiting or 1)
            log("PROTOCOL RH -> " + (reply.decode(errors="replace").strip() or "(no reply)"))
            ser.reset_input_buffer()
        return True

    def close_serial(self):
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None

    def serial_loop(self):
        """Owns the serial port: opens it, pumps node -> owner, and on loss drops everything and retries."""
        while True:
            if not self.open_serial():
                time.sleep(1.0)
                continue
            self.start_listening()
            try:
                while True:
                    data = self.ser.read(1)
                    if not data:
                        continue
                    waiting = self.ser.in_waiting
                    if waiting:
                        data += self.ser.read(waiting)
                    self.to_owner(data)
            except (serial.SerialException, OSError) as ex:
                log(f"serial port lost: {ex}")
            self.stop_listening()
            self.drop_clients()
            self.close_serial()
            time.sleep(1.0)

    def to_node(self, data):
        with self.ser_lock:
            ser = self.ser
            if ser is None:
                return
            try:
                ser.write(data)
            except (serial.SerialException, OSError) as ex:
                log(f"serial write failed: {ex}")
                return
        self.stats["to_node"] += len(data)
        if self.args.trace:
            log("-> " + hexdump(data))

    def to_owner(self, data):
        with self.owner_lock:
            owner = self.owner
        if owner is None:
            return  # nobody is listening: discard, as the S3 bridge does
        if self.args.trace:
            log("<- " + hexdump(data))
        try:
            owner.sendall(data)
            self.stats["to_client"] += len(data)
        except OSError:
            self.disconnect(owner)

    # --- TCP side ----------------------------------------------------------

    def start_listening(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if not sys.platform.startswith("win"):  # (on Windows this would allow two listeners on one port)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.args.listen, self.args.tcp_port))
        sock.listen(4)
        self.listener = sock
        threading.Thread(target=self.accept_loop, args=(sock,), daemon=True).start()
        log(f"listening on {self.args.listen}:{self.args.tcp_port}  (RotorHazard: socket://<this host>:{self.args.tcp_port})")

    def stop_listening(self):
        if self.listener:
            try:
                self.listener.close()
            except OSError:
                pass
            self.listener = None
            log("stopped listening")

    def accept_loop(self, listener):
        while True:
            try:
                conn, addr = listener.accept()
            except OSError:
                return  # listener closed
            tune_socket(conn)
            self.stats["connects"] += 1
            self.clients.add(conn)
            if self.args.verbose:
                log(f"connection from {addr[0]}:{addr[1]}")
            threading.Thread(target=self.client_loop, args=(conn, addr), daemon=True).start()

    def client_loop(self, conn, addr):
        try:
            while True:
                data = conn.recv(4096)
                if not data:
                    break
                self.take_over(conn, addr)
                self.to_node(data)
        except OSError:
            pass
        self.disconnect(conn)

    def take_over(self, conn, addr):
        """Makes conn the owner if it isn't already (it sent data); the previous owner is dropped."""
        with self.owner_lock:
            if self.owner is conn:
                return
            old = self.owner
            self.owner = conn
        self.stats["takeovers"] += 1
        if self.ser:
            try:
                self.ser.reset_input_buffer()  # don't hand the new owner the end of an old reply
            except Exception:
                pass
        log(f"client {addr[0]}:{addr[1]} owns the link" + (" (previous owner dropped)" if old else ""))
        if old is not None:
            self.disconnect(old)

    def disconnect(self, conn):
        with self.owner_lock:
            if self.owner is conn:
                self.owner = None
                log("owner disconnected")
        self.clients.discard(conn)
        try:
            conn.close()
        except OSError:
            pass

    def drop_clients(self):
        for conn in list(self.clients):
            self.disconnect(conn)

    # --- main --------------------------------------------------------------

    def stats_loop(self):
        last = dict(self.stats)
        while True:
            time.sleep(self.args.stats)
            s = dict(self.stats)
            rate = lambda k: (s[k] - last[k]) / self.args.stats  # noqa: E731
            log(f"to node {rate('to_node'):.0f} B/s, to client {rate('to_client'):.0f} B/s, "
                f"owner {'yes' if self.owner else 'no'}, clients {len(self.clients)}, "
                f"connects {s['connects']}, takeovers {s['takeovers']}, serial opens {s['serial_opens']}")
            last = s

    def run(self):
        if self.args.stats:
            threading.Thread(target=self.stats_loop, daemon=True).start()
        if not self.args.port:
            log("waiting for an Espressif USB serial port (use -p to choose one)")
        self.serial_loop()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-p", "--port", help="serial port of the C5 (default: the only Espressif USB device)")
    ap.add_argument("--baud", type=int, default=921600, help="baud rate (only matters for a USB-UART adapter)")
    ap.add_argument("--listen", default="0.0.0.0", help="address to listen on (127.0.0.1: this machine only)")
    ap.add_argument("--tcp-port", type=int, default=2217)
    ap.add_argument("--settle", type=float, default=2.0, help="seconds to wait after opening the port")
    ap.add_argument("--no-rh-mode", dest="rh_mode", action="store_false",
                    help="don't send PROTOCOL RH after opening the port")
    ap.add_argument("--stats", type=float, default=0, metavar="SECS", help="print traffic counters every SECS")
    ap.add_argument("--trace", action="store_true", help="print every byte passed, in hex")
    ap.add_argument("-v", "--verbose", action="store_true", help="log every TCP connection")
    ap.add_argument("--tools-dir", default=os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                                        "tools"), help=argparse.SUPPRESS)
    args = ap.parse_args()
    try:
        Bridge(args).run()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
