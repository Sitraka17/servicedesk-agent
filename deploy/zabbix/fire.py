"""Raise (or clear) the demo problems on the local Zabbix by sending values to its trapper port.

  python -m deploy.zabbix.fire             # four problems on three servers
  python -m deploy.zabbix.fire --storm     # one cause, twelve problems on five servers
  python -m deploy.zabbix.fire --resolve   # everything back to normal

The Zabbix sender protocol is written out below, so nothing has to be installed. Values go to
ZABBIX_SERVER (default 127.0.0.1) on ZABBIX_TRAPPER_PORT (default 10051). When ZABBIX_URL and
ZABBIX_TOKEN are set, the script also asks Zabbix how many problems are really open afterwards.
"""

import argparse
import json
import os
import re
import socket
import struct
import time

from zabbix_mcp import client

from .checks import CHECKS, DEFAULT, STORM, STORM_CAUSE

SERVER = os.environ.get("ZABBIX_SERVER", "127.0.0.1")
PORT = int(os.environ.get("ZABBIX_TRAPPER_PORT", "10051"))
CACHE_WAIT = 90   # seconds: a new item is unknown to the server until its configuration cache reloads
SETTLE_WAIT = 30  # seconds for the triggers to fire


def _read(sock: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("Zabbix closed the connection before the end of its answer.")
        data += chunk
    return data


def send(values: list[tuple]) -> dict:
    """One "sender data" request. Returns the counters of the answer: processed, failed, total.

    A value is (host, key, value), or (host, key, value, clock) to give it a time of its own in epoch
    seconds. metrics.py uses the second form to send history with timestamps in the past.
    """
    data = json.dumps({"request": "sender data", "data": [
        {"host": host, "key": key, "value": str(value), **({"clock": int(clock[0])} if clock else {})}
        for host, key, value, *clock in values]}).encode()
    # Header: "ZBXD", flags 1 (plain Zabbix protocol), data length, reserved, all little-endian.
    packet = b"ZBXD\x01" + struct.pack("<II", len(data), 0) + data
    with socket.create_connection((SERVER, PORT), timeout=10) as sock:
        sock.sendall(packet)
        magic, _flags, length, _reserved = struct.unpack("<4sBII", _read(sock, 13))
        if magic != b"ZBXD":
            raise ConnectionError(f"{SERVER}:{PORT} does not speak the Zabbix protocol.")
        answer = json.loads(_read(sock, length))
    counters = {k: int(v) for k, v in re.findall(r"(processed|failed|total): (\d+)", answer.get("info", ""))}
    return {"response": answer.get("response", ""), **counters}


def send_until_accepted(values: list[tuple[str, str, int]]) -> dict:
    """"failed" counts values for items the server does not know yet, so try again until there are none."""
    start = time.monotonic()
    while True:
        answer = send(values)
        if answer.get("response") == "success" and answer.get("failed") == 0:
            return answer
        if time.monotonic() - start > CACHE_WAIT:
            raise SystemExit(f"Zabbix still refuses values after {CACHE_WAIT} s: {answer}. Was seed.py run?")
        time.sleep(5)


def open_problems(values: list[tuple[str, str, int]]) -> tuple[list[dict], int]:
    """Ask Zabbix what is open on the demo checks, waiting a little for the triggers to catch up with the values.

    Returns the demo problems and the number of other open problems, which are none of this script's business.
    """
    name_of = {(host, key): name for host, key, name, _severity in CHECKS}
    demo = {(host, name) for (host, _key), name in name_of.items()}
    raised = {(host, name_of[host, key]) for host, key, value in values if value}
    cleared = {(host, name_of[host, key]) for host, key, value in values if not value}
    start = time.monotonic()
    while True:
        everything = client.open_problems(include_suppressed=True)
        problems = [p for p in everything if (p["host"], p["name"]) in demo]
        seen = {(p["host"], p["name"]) for p in problems}
        if (raised <= seen and not cleared & seen) or time.monotonic() - start > SETTLE_WAIT:
            return problems, len(everything) - len(problems)
        time.sleep(2)


def main():
    parser = argparse.ArgumentParser(description="Raise or clear the demo problems on the local Zabbix.")
    parser.add_argument("--storm", action="store_true", help=f"{STORM_CAUSE} goes down: twelve problems, one cause")
    parser.add_argument("--resolve", action="store_true", help="clear every demo problem")
    args = parser.parse_args()

    if args.resolve:
        values = [(host, key, 0) for host, key, _name, _severity in CHECKS]
    else:
        values = [(host, key, 1) for host, key in (STORM if args.storm else DEFAULT)]
    try:
        answer = send_until_accepted(values)
    except OSError as exc:
        raise SystemExit(f"Cannot send to the Zabbix trapper at {SERVER}:{PORT}: {exc}")
    hosts = sorted({v[0] for v in values})
    print(f"Sent {len(values)} values ({'0, all clear' if args.resolve else '1, problem'}) for "
          f"{len(hosts)} hosts to {SERVER}:{PORT}: {answer['processed']} processed, {answer['failed']} failed.")

    if not (os.environ.get("ZABBIX_URL") and os.environ.get("ZABBIX_TOKEN")):
        print("Set ZABBIX_URL and ZABBIX_TOKEN to have the open problems counted here.")
        return
    try:
        problems, others = open_problems(values)
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    for p in problems:
        print(f"  {p['started'][11:16]}  {p['severity_name']:<11}  {p['host']:<15}  {p['name']}")
    print(f"Zabbix shows {len(problems)} open problems on {len({p['host'] for p in problems})} hosts.")
    if others:
        print(f"({others} other open problems that do not belong to the demo are not listed.)")


if __name__ == "__main__":
    main()
