"""Import the pipeline template into a Zabbix, link it to a host, and print what Zabbix makes of it.

  uv run python -m zabbix_mcp.pipeline --serve &            # the metrics endpoint, on 127.0.0.1:9108
  eval "$(uv run python -m deploy.zabbix.seed)"             # ZABBIX_URL and ZABBIX_TOKEN of the demo Zabbix
  uv run python -m deploy.zabbix.template_check             # import, host, wait for values, print
  uv run python -m deploy.zabbix.template_check --no-import --macro '{$PIPELINE.UNACKED.MAX}=0'
  uv run python -m deploy.zabbix.template_check --export out.yaml    # the template as Zabbix writes it

It calls configuration.import with the template file, creates the host HOST in the group of the demo
when it is missing, links the template, sets {$PIPELINE.URL} and {$PIPELINE.INTERVAL} on the host (and
any --macro), waits until the items hold a value that is newer than the start (and newer than the
reload of the configuration cache when something changed), then prints every item with its last value
and every trigger with its state. The items that discard unchanged values (a heartbeat step in the
template) only have to hold a value, and an older one is printed with "(unchanged, not stored again)". It ends with exit code 1 when an item is not
supported or has no value, so it can serve as a check.

The default address of the endpoint is the one a container of the demo reaches the machine by
(host.docker.internal). The API token must be allowed to import templates and create hosts: the one
of seed.py is.
"""

import argparse
import os
import sys
import time

from zabbix_mcp import client

from .seed import GROUP

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE_NAME = "Alert to incident pipeline by HTTP"
TEMPLATE_FILE = os.path.join(HERE, "template", "template_alert_to_incident_pipeline_by_http", "7.0",
                             "template_alert_to_incident_pipeline_by_http.yaml")
HOST = "servicedesk-pipeline"
ENDPOINT = "http://host.docker.internal:9108/metrics.json"
INTERVAL = "10s"   # on the test host only, the template polls every minute
WAIT = 120         # seconds
CACHE_WAIT = 15    # seconds until the server works with a changed macro (its configuration cache reloads every 10)
HEARTBEAT = "20"   # preprocessing step "Discard unchanged with heartbeat": the item stores a value only when it changes
PRIORITIES = ["Not classified", "Information", "Warning", "Average", "High", "Disaster"]

_all = {"createMissing": True, "updateExisting": True, "deleteMissing": True}
IMPORT_RULES = {
    "template_groups": {"createMissing": True, "updateExisting": True},
    "templates": {"createMissing": True, "updateExisting": True},
    "items": _all, "triggers": _all, "discoveryRules": _all, "graphs": _all,
    "templateDashboards": _all, "valueMaps": _all,
}


def say(text: str):
    print(text, file=sys.stderr)


def import_template(path: str):
    with open(path, encoding="utf-8") as f:
        source = f.read()
    client.call("configuration.import", {"format": "yaml", "rules": IMPORT_RULES, "source": source})


def template_id() -> str:
    found = client.call("template.get", {"filter": {"host": [TEMPLATE_NAME]}, "output": ["templateid"]})
    if not found:
        raise client.ZabbixError(f"Template {TEMPLATE_NAME!r} is not in this Zabbix. Run without --no-import.")
    return found[0]["templateid"]


def export_template(path: str):
    text = client.call("configuration.export", {"format": "yaml", "options": {"templates": [template_id()]}})
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def parse_macros(pairs: list[str]) -> dict[str, str]:
    macros = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not (name.startswith("{$") and name.endswith("}")):
            raise ValueError(f"{pair!r} is not {{$NAME}}=VALUE")
        macros[name] = value
    return macros


def ensure_host(name: str, macros: dict[str, str]) -> tuple[str, str]:
    """The host, linked to the template, with exactly these macros. Returns its id and "created", "updated" or "unchanged"."""
    wanted = [{"macro": m, "value": v} for m, v in sorted(macros.items())]
    found = client.call("host.get", {"filter": {"host": [name]}, "output": ["hostid"],
                                     "selectMacros": ["macro", "value"], "selectParentTemplates": ["templateid"]})
    if found:
        hostid, linked = found[0]["hostid"], template_id()
        same = ({m["macro"]: m["value"] for m in found[0].get("macros") or []} == macros
                and [t["templateid"] for t in found[0].get("parentTemplates") or []] == [linked])
        if not same:
            client.call("host.update", {"hostid": hostid, "templates": [{"templateid": linked}], "macros": wanted})
        return hostid, "unchanged" if same else "updated"
    groups = client.call("hostgroup.get", {"filter": {"name": [GROUP]}, "output": ["groupid"]})
    groupid = groups[0]["groupid"] if groups else client.call("hostgroup.create", {"name": GROUP})["groupids"][0]
    created = client.call("host.create", {"host": name, "groups": [{"groupid": groupid}],
                                          "templates": [{"templateid": template_id()}], "macros": wanted})
    return created["hostids"][0], "created"


def items(hostid: str) -> list[dict]:
    """Items of the host, discovered ones included, by name. HTTP agent items first: they feed the others."""
    found = client.call("item.get", {
        "hostids": [hostid], "sortfield": "name",
        "output": ["itemid", "name", "key_", "type", "value_type", "units", "state", "error",
                   "lastvalue", "lastclock", "flags", "history"],
        "selectPreprocessing": ["type"]})
    return [{
        "name": i["name"], "key": i["key_"], "units": i["units"], "value": i["lastvalue"],
        "clock": int(i["lastclock"]), "supported": i["state"] == "0", "error": i["error"],
        "discovered": i["flags"] == "4", "master": i["type"] == "19", "stored": i["history"] != "0",
        "throttled": any(step["type"] == HEARTBEAT for step in i.get("preprocessing") or []),
    } for i in found]


def triggers(hostid: str) -> list[dict]:
    found = client.call("trigger.get", {
        "hostids": [hostid], "expandDescription": True, "sortfield": "description",
        "output": ["description", "priority", "value", "state", "error", "flags"],
        "selectDependencies": ["description"]})
    return [{
        "name": t["description"], "priority": PRIORITIES[int(t["priority"])], "problem": t["value"] == "1",
        "supported": t["state"] == "0", "error": t["error"], "discovered": t["flags"] == "4",
        "depends_on": [d["description"] for d in t.get("dependencies") or []],
    } for t in found]


def discovery_rules(hostid: str) -> list[dict]:
    found = client.call("discoveryrule.get", {"hostids": [hostid], "output": ["name", "key_", "state", "error"]})
    return [{"name": r["name"], "key": r["key_"], "supported": r["state"] == "0", "error": r["error"]} for r in found]


def missing(rows: list[dict], since: float) -> list[dict]:
    """The stored items that have no value newer than since, or that Zabbix cannot compute.

    An item that discards unchanged values only needs to hold a value: an old one means "the same since then".
    """
    return [i for i in rows if i["stored"] and (
        not i["supported"] or i["clock"] == 0 or (i["clock"] < since and not i["throttled"]))]


def wait_for_values(hostid: str, since: float, wait: int) -> list[dict]:
    """Poll until every stored item has a fresh value and discovery has made its items, or until wait is over."""
    deadline = time.monotonic() + wait
    while True:
        rows = items(hostid)
        if rows and not missing(rows, since) and any(i["discovered"] for i in rows):
            return rows
        if time.monotonic() >= deadline:
            return rows
        time.sleep(3)


def render(rows: list[dict], rules: list[dict], states: list[dict], since: float) -> str:
    stale = {i["key"] for i in missing(rows, since)}
    width = max((len(i["name"]) for i in rows), default=0)
    lines = [f"Items ({len(rows)}, of which {sum(i['discovered'] for i in rows)} discovered):"]
    for i in rows:
        if not i["stored"]:
            shown = "(master item, not stored)" if i["supported"] else f"NOT SUPPORTED: {i['error']}"
        elif not i["supported"]:
            shown = f"NOT SUPPORTED: {i['error']}"
        elif i["key"] in stale:
            shown = "NO FRESH VALUE"
        else:
            shown = f"{i['value']!r}" if i["value"] == "" else f"{i['value']} {i['units']}".rstrip()
            if i["clock"] < since:
                shown += "  (unchanged, not stored again)"
        lines.append(f"  {i['name']:<{width}}  {shown}")
    lines.append(f"Discovery rules ({len(rules)}):")
    lines += [f"  {r['name']}  {'supported' if r['supported'] else 'NOT SUPPORTED: ' + r['error']}" for r in rules]
    lines.append(f"Triggers ({len(states)}, of which {sum(t['problem'] for t in states)} in problem state):")
    for t in states:
        state = "PROBLEM" if t["problem"] else "ok"
        if not t["supported"]:
            state = f"UNKNOWN: {t['error']}"
        after = f"  (depends on: {'; '.join(t['depends_on'])})" if t["depends_on"] else ""
        lines.append(f"  {state:<8} {t['priority']:<12} {t['name']}{after}")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(
        description="Import the pipeline template into Zabbix, link it to a host and print item values and trigger states.",
        epilog="Needs ZABBIX_URL and ZABBIX_TOKEN, as printed by deploy.zabbix.seed.")
    parser.add_argument("--template", default=TEMPLATE_FILE, metavar="FILE", help="template file to import")
    parser.add_argument("--no-import", action="store_true", help="use the template that is in Zabbix already")
    parser.add_argument("--host", default=HOST, help=f"technical name of the host to create or reuse ({HOST})")
    parser.add_argument("--url", default=ENDPOINT, metavar="URL",
                        help=f"address of the metrics document as the Zabbix server reaches it ({ENDPOINT})")
    parser.add_argument("--macro", action="append", default=[], metavar="{$NAME}=VALUE",
                        help="one more macro on the host, to move a threshold. Can be given several times")
    parser.add_argument("--wait", type=int, default=WAIT, metavar="SECONDS",
                        help=f"how long to wait for fresh values ({WAIT})")
    parser.add_argument("--export", metavar="FILE", help="also write the template as Zabbix exports it")
    args = parser.parse_args()
    try:
        macros = {"{$PIPELINE.URL}": args.url, "{$PIPELINE.INTERVAL}": INTERVAL, **parse_macros(args.macro)}
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if not args.no_import:
            import_template(args.template)
            say(f"Imported {os.path.basename(args.template)} into Zabbix {client.version()}.")
        if args.export:
            export_template(args.export)
            say(f"Exported the template to {args.export}.")
        hostid, done = ensure_host(args.host, macros)
        say(f"Host {args.host!r} {done}, linked to {TEMPLATE_NAME!r}, "
            f"macros: {', '.join(f'{m}={v}' for m, v in sorted(macros.items()))}.")
        # After a change, only values the server computed with the new configuration count.
        since = time.time() + (0 if done == "unchanged" and args.no_import else CACHE_WAIT)
        say(f"Waiting for fresh values, up to {args.wait} s...")
        rows = wait_for_values(hostid, since, args.wait)
        time.sleep(2)  # the triggers are computed right after the values, not in the same instant
        print(render(rows, discovery_rules(hostid), triggers(hostid), since))
    except (client.ZabbixError, OSError) as exc:
        raise SystemExit(str(exc))
    bad = missing(rows, since)
    if bad or not rows:
        raise SystemExit(f"{len(bad)} items without a fresh value or not supported.")


if __name__ == "__main__":
    main()
