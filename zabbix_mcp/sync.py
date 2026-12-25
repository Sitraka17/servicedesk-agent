"""Pull the open problems from a real Zabbix, turn them into incidents, acknowledge them in Zabbix.

  python -m zabbix_mcp.sync                    # needs ZABBIX_URL and ZABBIX_TOKEN
  python -m zabbix_mcp.sync --dry-run          # shows what it would do, writes nothing anywhere
  python -m zabbix_mcp.sync --min-severity 3   # average and above only
  python -m zabbix_mcp.sync --no-fold          # one incident per server, to compare with the folding

The incident rules are the ones of servicenow_mcp/alerts.py (one incident per server, a note when the
server already has one, nothing for a host that is not in the CMDB, and one incident on the probable
root cause when the servers that depend on it alert with it). This module only adds the two ends:
read the problems, and write the incident number back as an acknowledgement. Folded problems are
acknowledged with the number of the root incident, all in one event.acknowledge call per incident
(two when some of them were acknowledged by hand before, those only get the message).

What is already done is decided on the incident database, not on the Zabbix flag: a problem is skipped
only when it is acknowledged and its check is tracked by an incident that is still open. So a second run
finds nothing left to do, and a problem that somebody acknowledged by hand before the first run still
gets its incident (and the incident number as a message). A Zabbix check that is tracked and that
Zabbix no longer lists is marked cleared, with a note on its incident (no note when a person resolved
that incident already). Suppressed problems (maintenance) are left alone. A problem on a host that is
not in the CMDB is not acknowledged, it stays visible in Zabbix and is reported on every run until the
CMDB is fixed. No LLM.

Problems with the tag target: servicedesk-agent are left alone too. They come from the template that
watches this pipeline from Zabbix (deploy/zabbix/template), and "the sync is failing" is not a ticket
the sync can open. Without this rule the trigger "problems on hosts missing from the CMDB" would count
its own problem on the next run and never close.

One limit: the folding only sees the problems this run takes. When the problem of the root is suppressed
by a maintenance period or is below --min-severity, the root does not count as alerting, so the servers
that depend on it are not folded and each keeps the ordinary rules.

Every real run (not a dry run) leaves one row in the table sync_runs: when, how long, the counts, or
the error. That holds for the command line and for the MCP tool sync_zabbix_problems, both go through
run_recorded. zabbix_mcp/pipeline.py reads the table to say whether the sync is alive.
"""

import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import contextmanager

from servicenow_mcp import alerts, store

from . import client, pipeline


OWN_TAG = ("target", "servicedesk-agent")  # template tag of deploy/zabbix/template, inherited by its problems


def about_the_pipeline(problem: dict) -> bool:
    return any((t.get("tag"), t.get("value")) == OWN_TAG for t in problem.get("tags") or [])


def to_alerts(problems: list[dict]) -> list[alerts.Alert]:
    """Same normalized alerts as the Zabbix webhook gives, so the key of a check is the same both ways."""
    return alerts.parse_zabbix([{
        "event_id": p["event_id"],
        "trigger_id": p["trigger_id"],
        "event_value": "1",
        "host": p["host"],
        "trigger": p["name"],
        "severity": p["severity_name"],
        "time": p["started"][:16].replace("T", " "),
    } for p in problems])


@contextmanager
def scratch_db():
    """Point the store at a throwaway copy of the database: the real rules run, the real data stays as it is."""
    real, before = store.db_path(), os.environ.get("SNOW_DB")
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "snow.db")
        if os.path.exists(real):
            shutil.copyfile(real, copy)
        else:
            store.reset(copy)
        os.environ["SNOW_DB"] = copy
        try:
            yield
        finally:
            if before is None:
                del os.environ["SNOW_DB"]
            else:
                os.environ["SNOW_DB"] = before


FIRING = """SELECT a.alert_key, a.host, a.name, a.severity, i.state
            FROM alerts a LEFT JOIN incidents i ON i.number = a.incident
            WHERE a.source = 'zabbix' AND a.status = 'firing'"""


def _ingest(problems: list[dict], open_keys: set[str], fold: bool = True) -> tuple[list[dict], list[dict], dict]:
    """Apply the rules to the problems that are not tracked yet, and clear the checks Zabbix no longer lists."""
    with store.connect() as conn:
        firing = [dict(r) for r in conn.execute(FIRING)]
    tracked = {r["alert_key"] for r in firing if r["state"] in store.OPEN_STATES}
    todo = [p for p, a in zip(problems, to_alerts(problems)) if not (p["acknowledged"] and a.key in tracked)]
    gone = [alerts.Alert("zabbix", r["alert_key"], r["host"], r["name"], r["severity"], False, r["name"], "")
            for r in firing if r["alert_key"] not in open_keys]
    actions = alerts.ingest(to_alerts(todo) + gone, fold)
    with store.connect() as conn:
        incident_of = {r["alert_key"]: r["incident"] for r in conn.execute(
            "SELECT alert_key, incident FROM alerts WHERE status = 'firing' AND incident IS NOT NULL")}
    return todo, actions, incident_of


def message_for(incident: str) -> str:
    return f"Tracked in incident {incident} (opened or updated by the service desk sync)."


def run(min_severity: int | None = None, dry_run: bool = False, fold: bool = True) -> dict:
    """Do one pass and return what happened, with the measured numbers.

    fold=False gives one incident per server even when a probable root cause could be named.
    """
    everything = client.open_problems(include_suppressed=True)
    open_keys = {a.key for a in to_alerts(everything)}
    own = [p for p in everything if about_the_pipeline(p)]
    wanted = [p for p in everything if not p["suppressed"] and p["severity"] >= (min_severity or 0) and p not in own]
    if dry_run:
        with scratch_db():
            problems, actions, incident_of = _ingest(wanted, open_keys, fold)
    else:
        problems, actions, incident_of = _ingest(wanted, open_keys, fold)

    problems_of: dict[str, list[dict]] = {}
    for problem, alert in zip(problems, to_alerts(problems)):
        if alert.key in incident_of:
            problems_of.setdefault(incident_of[alert.key], []).append(problem)

    acknowledgements, confirmed, failed = [], 0, 0
    for incident, group in problems_of.items():
        ack = {"incident": incident, "event_ids": [p["event_id"] for p in group], "message": message_for(incident)}
        if not dry_run:
            # A problem somebody acknowledged by hand only gets the message with the incident number.
            new = [p["event_id"] for p in group if not p["acknowledged"]]
            by_hand = [p["event_id"] for p in group if p["acknowledged"]]
            ack["confirmed"] = []
            try:
                for action, ids in ((client.ACK_WITH_MESSAGE, new), (client.MESSAGE_ONLY, by_hand)):
                    if ids:
                        ack["confirmed"] += client.acknowledge(ids, ack["message"], action)
            except client.ZabbixError as exc:
                # The incident is written already: keep going, report it, the next run catches up.
                ack["error"] = str(exc)
                failed += 1
            confirmed += len(ack["confirmed"])
        acknowledgements.append(ack)

    written = {e for ack in acknowledgements for e in ack.get("confirmed", [])}
    return {
        "dry_run": dry_run,
        "actions": actions,
        "acknowledgements": acknowledgements,
        # What Zabbix listed, for the pipeline metrics. unacknowledged counts the problems this run could
        # take (not suppressed, at or above the minimum severity, not about the pipeline itself) that
        # carry no acknowledgement after it.
        "zabbix": {
            "problems_open": len(everything),
            "about_the_pipeline": len(own),
            "unacknowledged": sum(1 for p in wanted if not p["acknowledged"] and p["event_id"] not in written),
        },
        "summary": {
            "problems_in": len(problems),
            "incidents_created": len({a["incident"] for a in actions if a["action"] == "created"}),
            "incidents_updated": len({a["incident"] for a in actions if a["action"] == "noted"}),
            "folded": sum(a.get("folded", 0) for a in actions),
            "to_acknowledge": sum(len(a["event_ids"]) for a in acknowledgements),
            "acknowledged": confirmed,
            "unmatched": sum(1 for a in actions if a["action"] == "unmatched"),
            "cleared": sum(1 for a in actions if a["action"] == "cleared"),
            "acknowledgements_failed": failed,
        },
    }


def render(result: dict) -> str:
    s, would = result["summary"], "would be " if result["dry_run"] else ""
    lines = [json.dumps(a) for a in result["actions"]]
    for a in result["actions"]:
        if a.get("probable_root_cause"):
            lines.append(f"Folding: {a['folded']} problems on {', '.join(a['symptoms'])} "
                         f"{'would go' if result['dry_run'] else 'go'} to "
                         f"{a['incident']} on {a['ci']}, the server they depend on (a dependency rule, not a diagnosis).")
    lines += [json.dumps({"action": "acknowledge", **a}) for a in result["acknowledgements"]]
    lines.append(
        f"{s['problems_in']} problems in, {s['incidents_created']} incidents {would}created, "
        f"{s['incidents_updated']} {would}updated, "
        f"{s['folded']} problems {would}folded as symptoms of a probable root cause, "
        + (f"{s['to_acknowledge']} problems would be acknowledged" if result["dry_run"]
           else f"{s['acknowledged']} of {s['to_acknowledge']} problems acknowledged")
        + f", {s['unmatched']} on hosts missing from the CMDB."
        + (f" {s['cleared']} checks {would}cleared." if s["cleared"] else "")
    )
    if result.get("zabbix", {}).get("about_the_pipeline"):
        lines.append(f"{result['zabbix']['about_the_pipeline']} problems about this pipeline itself "
                     f"(tag {OWN_TAG[0]}: {OWN_TAG[1]}) left alone.")
    if s["acknowledgements_failed"]:
        lines.append(f"{s['acknowledgements_failed']} acknowledgements failed, see the error above. "
                     "The incidents are written, run the sync again to acknowledge.")
    if result["dry_run"]:
        lines.append("Dry run: nothing was written, neither to the incidents nor to Zabbix.")
    return "\n".join(lines)


def remember(started: float, duration: float, result: dict | None = None, error: str = ""):
    """Keep the run for zabbix_mcp/pipeline.py. A sync that worked must not fail because of its own bookkeeping."""
    try:
        pipeline.record_sync(started, duration, result, error)
    except (sqlite3.Error, OSError) as exc:
        print(f"Could not record this run for the pipeline metrics: {exc}", file=sys.stderr)


def run_recorded(min_severity: int | None = None, dry_run: bool = False, fold: bool = True) -> dict:
    """run(), plus one row in sync_runs for every real run: a good one with its counts, a failed one with its error.

    The command line and the MCP tool both call this, so the pipeline metrics see a sync whoever started it.
    A dry run is not recorded. The error of a failed run is raised again after it is written down.
    """
    started, clock = time.time(), time.monotonic()
    try:
        result = run(min_severity, dry_run, fold)
    except client.ZabbixError as exc:
        if not dry_run:
            remember(started, time.monotonic() - clock, error=str(exc))
        raise
    if not dry_run:
        remember(started, time.monotonic() - clock, result)
    return result


def main():
    parser = argparse.ArgumentParser(description="Turn the open Zabbix problems into incidents and acknowledge them.")
    parser.add_argument("--dry-run", action="store_true", help="print what would be done, write nothing anywhere")
    parser.add_argument("--min-severity", type=int, choices=range(6), metavar="0-5",
                        help="lowest Zabbix severity to take: 2 warning, 3 average, 4 high, 5 disaster. "
                             "A root cause whose own problem is below it is not seen, so nothing folds on it")
    parser.add_argument("--no-fold", action="store_true",
                        help="do not fold symptoms on a probable root cause: one incident per server")
    args = parser.parse_args()
    try:
        result = run_recorded(args.min_severity, args.dry_run, not args.no_fold)
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    print(render(result))
    if result["summary"]["acknowledgements_failed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
