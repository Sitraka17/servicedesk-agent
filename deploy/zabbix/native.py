"""Ask Zabbix itself the same question, to compare: timeleft() on the disk item that metrics.py filled.

  python -m deploy.zabbix.native

Run metrics.py first. This creates two calculated items on db-prod-01 when they are missing, waits
for their first value and prints it in hours:

  demo.native.timeleft14   timeleft(/db-prod-01/vfs.fs.pused[/var/lib/postgresql],14d,95)
  demo.native.timeleft56   timeleft(/db-prod-01/vfs.fs.pused[/var/lib/postgresql],56d,95)

timeleft() fits a straight line through the window you give it and returns one number of seconds,
with no interval. Two windows are here because the answer depends on the window.

The last line is something only an invented series can give: when it really gets to 95 %. The series
of predict/series.py is known in advance, so the script reads where Zabbix has its first point and
counts the hours from now to the crossing.
"""

import argparse
import os
import time

from predict import series
from zabbix_mcp import client

LIMIT = 95.0
WINDOWS = ("14d", "56d")
FIRST_VALUE_WAIT = 90  # seconds: the configuration cache has to reload, then the item is computed
DELAY = "15s"


def formula(s: series.Series, window: str) -> str:
    return f"timeleft(/{s.host}/{s.key},{window},{LIMIT:g})"


def ensure_item(s: series.Series, window: str) -> dict:
    """The calculated item of one window, created when it is missing."""
    key = f"demo.native.timeleft{window[:-1]}"
    found = client.get_item(s.host, key)
    if found is None:
        client.call("item.create", {"hostid": client.get_host(s.host)["host_id"], "name": formula(s, window),
                                    "key_": key, "type": 15, "value_type": 0, "units": "s", "delay": DELAY,
                                    "params": formula(s, window)})
        found = client.get_item(s.host, key)
    return found


def latest(item: dict, since: int) -> float | None:
    """The newest value of an item, waiting for the first one. None when nothing came."""
    start = time.monotonic()
    while True:
        rows = client.history(item, since, limit=1)
        if rows or time.monotonic() - start > FIRST_VALUE_WAIT:
            return rows[-1][1] if rows else None
        time.sleep(3)


def said(value: float | None) -> str:
    """What timeleft() answered, in words. It returns -1 on an error and 1.79E+308 for "never"."""
    if value is None:
        return f"no value after {FIRST_VALUE_WAIT} s."
    if value < 0:
        return f"{value:g}, which is how Zabbix reports that it could not compute it."
    if value > 1e300:
        return "never, according to this fit."
    return f"{value:.0f} s, about {value / 3600:.0f} h, no interval."


def real_hours(s: series.Series, first_clock: int, now: int) -> float:
    """Hours from now until the invented series reaches LIMIT, given where its first point sits in Zabbix."""
    reached = next(i for i, v in enumerate(s.values) if v >= LIMIT)
    return (first_clock + reached * s.step - now) / 3600


def main():
    argparse.ArgumentParser(description="Compare with the Zabbix function timeleft() on the demo disk item.").parse_args()
    if not (os.environ.get("ZABBIX_URL") and os.environ.get("ZABBIX_TOKEN")):
        raise SystemExit('Set ZABBIX_URL and ZABBIX_TOKEN first: eval "$(python -m deploy.zabbix.seed)".')
    s = series.disk_used()
    now = int(time.time())
    try:
        source = client.get_item(s.host, s.key)
        stored = client.history(source, 0) if source else []
        if not stored:
            raise SystemExit(f"{s.host} {s.key} has no history. Run python -m deploy.zabbix.metrics first.")
        for window in WINDOWS:
            item = ensure_item(s, window)
            value = latest(item, now - 3600)
            print(f"Zabbix {formula(s, window)}: {said(value)}")
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    print(f"The invented series reaches {LIMIT:g} % {real_hours(s, stored[0][0], now):.0f} h from now. "
          "That is known only because the data is made up.")


if __name__ == "__main__":
    main()
