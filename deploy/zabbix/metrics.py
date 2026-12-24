"""Give four demo hosts a numeric item with some weeks of fictional history, for predict/zabbix.py to read.

  python -m deploy.zabbix.metrics                 # create the items, backfill their history up to this hour
  python -m deploy.zabbix.metrics --no-anomaly    # the same, without the queue that builds up at the end

Run seed.py first: this script needs ZABBIX_URL and ZABBIX_TOKEN, and the hosts it created.

The values are the invented series of predict/series.py, moved by whole weeks so that they end at the
present hour and keep their weekday and their hour:

  db-prod-01     vfs.fs.pused[/var/lib/postgresql]   float, %          up to 8 weeks, on its way to 95 %
  db-prod-03     vfs.fs.pused[/var/lib/postgresql]   float, %          the same shape with other noise, for the replica
  mail-ex-01     mail.queue.size                     unsigned          up to 6 weeks, daily pattern
  web-portal-01  web.response.time                   float, s          up to 6 weeks, daily pattern

Unless --no-anomaly is given, the mail queue gets 150 messages more during its last three hours, so
that the detection has something to find. The script says so when it does it.

How the history gets there: the values are sent to the trapper port with the Zabbix sender protocol,
each with its own "clock" in the past, oldest first, 250 per request. The real server takes them
(checked on 8.0.1, see README.md in this folder). The items keep 90 days of history, more than the
default of 31, so that the housekeeper leaves the oldest weeks alone.

A second run sends only the hours that are newer than what the item already has.
"""

import argparse
import os
import time
from dataclasses import replace

from predict import series
from zabbix_mcp import client

from . import fire, seed

KEEP = "90d"          # history period of the demo items
BATCH = 250           # values per request, the batch size of the zabbix_sender utility
VISIBLE_WAIT = 60     # seconds for the history syncer to write what the trapper accepted
BUILD_UP = 150.0      # messages added to the last hours of the mail queue
BUILD_UP_HOURS = 3
REPLICA = "db-prod-03"  # no incident is open on it in the seed data, so a prediction opens one there


def demo_series() -> list[tuple[series.Series, int, int]]:
    """The series to send: (series, Zabbix value type 0 float or 3 unsigned, points to send at most)."""
    return [
        (series.disk_used(), 0, 8 * 168),
        (replace(series.disk_used(seed=4), host=REPLICA), 0, 8 * 168),
        (series.mail_queue(), 3, 6 * 168),
        (series.response_time(), 0, 6 * 168),
    ]


def window(s: series.Series, points: int, now: int) -> list[tuple[int, float]]:
    """The first points of a series as (clock, value), moved by whole weeks to end at the hour of now.

    The last point kept is the latest one, among the first `points`, that falls on the same weekday
    and hour as now, so a Sunday cleanup in the series stays on a Sunday.
    """
    this_hour = now - now % s.step
    last = max(i for i in range(min(points, len(s))) if (this_hour - s.time_of(i)) % series.WEEK == 0)
    shift = this_hour - s.time_of(last)
    return [(s.time_of(i) + shift, s.values[i]) for i in range(last + 1)]


def build_up(points: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """The queue stops emptying: BUILD_UP messages more on each of the last BUILD_UP_HOURS points."""
    cut = len(points) - BUILD_UP_HOURS
    return points[:cut] + [(clock, value + BUILD_UP) for clock, value in points[cut:]]


def ensure_item(s: series.Series, value_type: int, senders: str) -> dict:
    """The trapper item of one series, created when it is missing. Returns it the way client.get_item does."""
    found = client.get_item(s.host, s.key)
    if found is None:
        host = client.get_host(s.host)
        client.call("item.create", {"hostid": host["host_id"], "name": s.name, "key_": s.key, "type": 2,
                                    "value_type": value_type, "units": s.unit, "history": KEEP,
                                    "trapper_hosts": senders})
        found = client.get_item(s.host, s.key)
    return found


def backfill(s: series.Series, value_type: int, points: list[tuple[int, float]]) -> dict:
    """Send the points oldest first, in batches. An item the server does not know yet refuses a whole batch."""
    values = [(s.host, s.key, int(value) if value_type == 3 else value, clock) for clock, value in points]
    processed, start = 0, time.monotonic()
    for at in range(0, len(values), BATCH):
        batch = values[at:at + BATCH]
        while True:
            answer = fire.send(batch)
            if answer.get("response") == "success" and answer.get("failed") == 0:
                break
            if answer.get("processed") or time.monotonic() - start > fire.CACHE_WAIT:
                raise SystemExit(f"Zabbix refused values of {s.host} {s.key}: {answer}. Was seed.py run, and is "
                                 "the item open to this sender?")
            time.sleep(5)
        processed += answer["processed"]
    return {"sent": len(values), "processed": processed}


def wait_until_visible(item: dict, first: int, expected: int) -> tuple[int, float]:
    """Poll history.get until the values are readable. Returns how many are, and after how many seconds."""
    start = time.monotonic()
    while True:
        seen = len(client.history(item, first))
        if seen >= expected or time.monotonic() - start > VISIBLE_WAIT:
            return seen, time.monotonic() - start
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="Create four numeric demo items and backfill fictional history.")
    parser.add_argument("--no-anomaly", action="store_true", help="leave the last hours of the mail queue as they are")
    args = parser.parse_args()
    if not (os.environ.get("ZABBIX_URL") and os.environ.get("ZABBIX_TOKEN")):
        raise SystemExit('Set ZABBIX_URL and ZABBIX_TOKEN first: eval "$(python -m deploy.zabbix.seed)".')
    now = int(time.time())
    try:
        senders = seed.trapper_hosts()
        for s, value_type, count in demo_series():
            item = ensure_item(s, value_type, senders)
            points = window(s, count, now)
            injected = s.key == "mail.queue.size" and not args.no_anomaly
            if injected:
                points = build_up(points)
            known = client.history(item, points[0][0])
            new = [p for p in points if not known or p[0] > known[-1][0]]
            if not new:
                print(f"{s.host} {s.key}: {len(known)} values already there, nothing newer to send.")
                continue
            if injected:
                print(f"Injected on purpose: {BUILD_UP:g} more messages on the last {BUILD_UP_HOURS} hours of {s.host} {s.key}.")
            start = time.monotonic()
            answer = backfill(s, value_type, new)
            seen, waited = wait_until_visible(item, points[0][0], len(known) + len(new))
            print(f"{s.host} {s.key}: sent {answer['sent']} hourly values from {stamp(new[0][0])} to "
                  f"{stamp(new[-1][0])} UTC with their past timestamps, {answer['processed']} processed, "
                  f"{seen} readable through history.get {time.monotonic() - start:.0f} s later "
                  f"(waited {waited:.0f} s for the last ones).")
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    except OSError as exc:
        raise SystemExit(f"Cannot send to the Zabbix trapper at {fire.SERVER}:{fire.PORT}: {exc}")


def stamp(clock: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(clock))


if __name__ == "__main__":
    main()
