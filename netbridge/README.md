# netbridge: a C5 node over TCP, from a PC

`netbridge.py` makes a Widscan58 C5 plugged into this computer's USB reachable
over TCP, so a RotorHazard server can use it as a network node
(`socket://host:port`). It stands in for the ESP32-S3-ETH bridge planned in
[docs/NetworkGate.md](../docs/NetworkGate.md), so the network path can be
tested before that hardware exists.

```
RotorHazard (socket:// patch) ──TCP, TCP_NODELAY──► netbridge.py ──USB serial──► C5 (RotorHazard mode)
```

RotorHazard needs the `socket://` serial-port support from the
`socket-serial-ports` branch of `../RotorHazard`.

## Use

```sh
pip install pyserial
python netbridge/netbridge.py --stats 10              # the only Espressif USB device, TCP port 2217
python netbridge/netbridge.py -p COM7 --listen 127.0.0.1
```

In RotorHazard: Advanced Settings → Hardware → Serial Ports, add
`socket://127.0.0.1:2217` (same machine) or `socket://<this PC's IP>:2217`.
Or in its `config.json`: `"SERIAL_PORTS": ["socket://127.0.0.1:2217"]`.

Close the web UI and other tools first: only one program can hold the C5's
serial port.

## Behaviour

- **Opening the port.** The port is opened with DTR and RTS cleared, as
  RotorHazard does; on the C5's USB this may reset the board. The bridge waits
  `--settle` seconds (2), then sends `PROTOCOL RH` (unless `--no-rh-mode`) so a
  board left in monitor mode answers RotorHazard.
- **Listening only while the board is there.** The TCP port accepts
  connections only while the serial port is open. RotorHazard uses that to
  notice a node that appears later, as it does for USB nodes. When the board is
  unplugged or the port fails, clients are dropped and the bridge stops
  listening, then reopens the port every second.
- **One owner.** Any number of clients may connect, but the one that last sent
  data owns the link: its bytes go to the C5, the C5's bytes go to it, and the
  previous owner is disconnected. RotorHazard's reachability checks (connect
  and close, no data) never disturb the owner, and a reconnecting server takes
  over a stale connection at once.
- **No buffering.** Bytes are forwarded as soon as they arrive, with
  TCP_NODELAY and TCP keepalive on each connection.

Options: `--trace` prints every byte in hex; `-v` logs each connection;
`--stats N` prints traffic counters every N seconds; `-p` also takes a pyserial
URL (e.g. `socket://…` to a fake node, for testing).

## Measuring: rtt_check.py

Times the node protocol through the bridge as RotorHazard would use it, with
RotorHazard **not** connected (it takes over the link):

```sh
python netbridge/rtt_check.py socket://127.0.0.1:2217            # READ_REVISION_CODE round trips + polling loops
python netbridge/rtt_check.py socket://127.0.0.1:2217 --nagle    # the same with Nagle on, to see the stall
```

Against a fake node on the same machine (no USB in the path) the bridge adds
about 0.04 ms per round trip; a 2-seat polling loop took 0.4 ms.
With a real C5 on USB (Windows), a READ_REVISION_CODE round trip took 0.13 ms
(median, p99 0.21 ms) and an 8-seat polling loop 3.8 ms (24 round trips), with
no errors.

## Testing it all on one machine

1. Plug in the C5 (Widscan58 firmware; it boots in RotorHazard mode).
2. `python netbridge/netbridge.py --stats 10`
3. Optional: `python netbridge/rtt_check.py socket://127.0.0.1:2217`, then
   stop it.
4. Check RotorHazard's own node code against it:
   `python tools/rh_check.py --rh ../RotorHazard --port socket://127.0.0.1:2217`
   (from this repo, with RotorHazard's Python environment).
5. Run the RotorHazard server (the `socket-serial-ports` branch) with
   `socket://127.0.0.1:2217` as its serial port.
6. Try failures: stop and restart the bridge, unplug and re-plug the C5,
   restart the server. Each should recover by itself within a few seconds,
   with frequencies and thresholds restored.
