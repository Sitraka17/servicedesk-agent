"""Small client for the Zabbix JSON-RPC API (written from the 7.0 LTS documentation, run on 7.0.33 and 8.0.1).

It reads ZABBIX_URL (the frontend address, with or without /api_jsonrpc.php) and ZABBIX_TOKEN
(an API token) from the environment. Zabbix returns every value as a string, so the functions
here cast what they hand back.
"""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

TIMEOUT = 10  # seconds
SEVERITY_NAMES = ["Not classified", "Information", "Warning", "Average", "High", "Disaster"]
NO_AUTH = {"apiinfo.version", "user.login"}  # refused with a token (7.0 both, 8.0 user.login only)
ACK_WITH_MESSAGE = 6  # event.acknowledge bitmask: 2 acknowledge + 4 add message
MESSAGE_ONLY = 4      # for a problem somebody acknowledged already
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class ZabbixError(RuntimeError):
    """Anything that went wrong while talking to Zabbix, with a message a human can act on."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would follow a redirect and carry the token along, even to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ZabbixError(f"Zabbix redirected to {newurl}. Set ZABBIX_URL to the final address.")


_opener = urllib.request.build_opener(_NoRedirect)


def is_local(url: str) -> bool:
    return (urllib.parse.urlsplit(url).hostname or "") in LOCAL_HOSTS


def api_url() -> str:
    url = os.environ.get("ZABBIX_URL", "").strip()
    if not url:
        raise ZabbixError("ZABBIX_URL is not set. Give the frontend address, for example http://localhost:8080")
    scheme = urllib.parse.urlsplit(url).scheme
    if scheme not in ("http", "https"):
        raise ZabbixError("ZABBIX_URL must start with http:// or https://")
    if scheme == "http" and not is_local(url) and os.environ.get("ZABBIX_ALLOW_HTTP", "") != "1":
        raise ZabbixError("ZABBIX_URL is plain http on a host that is not this machine, so the API token would "
                          "travel in clear. Use https, or set ZABBIX_ALLOW_HTTP=1 if you accept that.")
    return url if url.endswith("api_jsonrpc.php") else url.rstrip("/") + "/api_jsonrpc.php"


def call(method: str, params=None):
    """Send one JSON-RPC request and return its result. Raises ZabbixError on any failure."""
    url = api_url()
    headers = {"Content-Type": "application/json-rpc"}
    if method not in NO_AUTH:
        token = os.environ.get("ZABBIX_TOKEN", "").strip()
        if not token:
            raise ZabbixError("ZABBIX_TOKEN is not set. Create an API token in Zabbix (Users, API tokens).")
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps({"jsonrpc": "2.0", "method": method, "params": {} if params is None else params, "id": 1})
    req = urllib.request.Request(url, data=body.encode(), headers=headers)
    try:
        with _opener.open(req, timeout=TIMEOUT) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise ZabbixError(f"Zabbix answered HTTP {exc.code} on {method} ({url}).") from exc
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise ZabbixError(f"Cannot reach Zabbix at {url}: {reason}") from exc
    try:
        answer = json.loads(raw)
    except ValueError as exc:
        raise ZabbixError(f"Zabbix did not answer with JSON on {method}. Is {url} the right address?") from exc
    if not isinstance(answer, dict) or ("error" not in answer and "result" not in answer):
        raise ZabbixError(f"Unexpected answer from Zabbix on {method}.")
    if "error" in answer:
        err = answer["error"] if isinstance(answer["error"], dict) else {"message": str(answer["error"])}
        text = " ".join(str(err[k]) for k in ("message", "data") if err.get(k))
        raise ZabbixError(f"Zabbix API error on {method}: {text or 'no detail given'}")
    return answer["result"]


def version() -> str:
    """Version of the Zabbix API. Needs no token, so it is the right readiness probe."""
    return str(call("apiinfo.version"))


def _host(h: dict) -> dict:
    return {
        "host_id": str(h.get("hostid", "")),
        "host": h.get("host", ""),
        "name": h.get("name") or h.get("host", ""),
        "enabled": str(h.get("status", "0")) == "0",
        "in_maintenance": str(h.get("maintenance_status", "0")) == "1",
        "description": h.get("description", ""),
        "groups": [g.get("name", "") for g in h.get("hostgroups") or []],
        "tags": [{"tag": t.get("tag", ""), "value": t.get("value", "")} for t in h.get("tags") or []],
    }


def get_host(name: str) -> dict | None:
    """Look a host up by its technical name. None when Zabbix does not know it."""
    found = call("host.get", {
        "filter": {"host": [name.strip()]},
        "output": ["hostid", "host", "name", "status", "description", "maintenance_status"],
        "selectHostGroups": ["groupid", "name"],
        "selectTags": ["tag", "value"],
    })
    return _host(found[0]) if found else None


host = get_host  # short name; open_problems has a "host" argument, so it calls get_host


def open_problems(min_severity: int | None = None, host: str | None = None,
                  unacknowledged_only: bool = False, limit: int | None = None,
                  include_suppressed: bool = False) -> list[dict]:
    """Unresolved problems, oldest first, as plain dicts.

    min_severity uses the Zabbix scale: 0 not classified, 1 information, 2 warning, 3 average,
    4 high, 5 disaster. host is a technical host name. Problems suppressed by a maintenance period
    or by hand are left out unless include_suppressed is set.
    """
    params: dict = {"output": "extend", "selectTags": "extend", "recent": False,
                    "sortfield": ["eventid"], "sortorder": "ASC"}
    if not include_suppressed:
        params["suppressed"] = False
    if min_severity:
        if min_severity not in range(6):
            raise ZabbixError("min_severity must be between 0 and 5.")
        params["severities"] = list(range(min_severity, 6))
    if unacknowledged_only:
        params["acknowledged"] = False
    if limit:
        params["limit"] = limit
    if host:
        known = get_host(host)
        if known is None:
            raise ZabbixError(f"Host {host!r} not found in Zabbix.")
        params["hostids"] = [known["host_id"]]
    problems = call("problem.get", params)
    if not problems:
        return []

    # problem.get cannot return the host, event.get can.
    events = call("event.get", {"eventids": [p["eventid"] for p in problems], "output": ["eventid"],
                                "selectHosts": ["hostid", "host", "name"]})
    # A trigger can span several hosts. Lowest host id first, so "host" does not depend on the order of the answer.
    hosts_of = {e["eventid"]: [h.get("host", "") for h in sorted(e.get("hosts") or [],
                                                                  key=lambda h: int(h.get("hostid", 0)))]
                for e in events}

    out = []
    for p in problems:
        severity = int(p.get("severity", 0))
        started = datetime.fromtimestamp(int(p.get("clock", 0)), timezone.utc)
        out.append({
            "event_id": str(p["eventid"]),
            "trigger_id": str(p.get("objectid", "")),
            "host": (hosts_of.get(p["eventid"]) or [""])[0],
            "hosts": hosts_of.get(p["eventid"], []),
            "name": p.get("name", ""),
            "severity": severity,
            "severity_name": SEVERITY_NAMES[severity] if 0 <= severity < 6 else str(severity),
            "started": started.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "acknowledged": str(p.get("acknowledged", "0")) == "1",
            "suppressed": str(p.get("suppressed", "0")) == "1",
            "tags": [{"tag": t.get("tag", ""), "value": t.get("value", "")} for t in p.get("tags") or []],
        })
    return out


NUMERIC_TYPES = {"0": "float", "3": "unsigned"}  # item value_type: the two that hold numbers
HISTORY_LIMIT = 50000  # rows per call, the newest ones are kept


def _item(i: dict) -> dict:
    return {
        "item_id": str(i.get("itemid", "")),
        "name": i.get("name", ""),
        "key": i.get("key_", ""),
        "value_type": str(i.get("value_type", "")),
        "units": i.get("units", ""),
        "numeric": str(i.get("value_type", "")) in NUMERIC_TYPES,
    }


ITEM_FIELDS = ["itemid", "name", "key_", "value_type", "units"]


def get_item(host: str, key: str) -> dict | None:
    """One item of a host by its exact key. None when the host has no such item."""
    known = get_host(host)
    if known is None:
        raise ZabbixError(f"Host {host!r} not found in Zabbix.")
    found = call("item.get", {"hostids": [known["host_id"]], "filter": {"key_": [key.strip()]}, "output": ITEM_FIELDS})
    return _item(found[0]) if found else None


def numeric_items(host: str, limit: int = 50) -> list[dict]:
    """The items of a host that hold numbers, by name. These are the ones a forecast can read."""
    known = get_host(host)
    if known is None:
        raise ZabbixError(f"Host {host!r} not found in Zabbix.")
    found = call("item.get", {"hostids": [known["host_id"]], "filter": {"value_type": sorted(NUMERIC_TYPES)},
                              "output": ITEM_FIELDS, "sortfield": "name", "limit": limit})
    return [_item(i) for i in found]


def history(item: dict, time_from: int, time_till: int | None = None, limit: int = HISTORY_LIMIT) -> list[tuple[int, float]]:
    """Read-only: the stored values of one numeric item as (clock, value), oldest first.

    item comes from get_item. history.get reads one table per value type and its default is the
    unsigned one, so the type of the item is always sent: without it a float item returns nothing.
    When there are more rows than limit, the newest are kept.
    """
    if item["value_type"] not in NUMERIC_TYPES:
        raise ZabbixError(f"Item {item['key']!r} does not hold numbers (value type {item['value_type']}).")
    params = {"output": "extend", "history": int(item["value_type"]), "itemids": [item["item_id"]],
              "time_from": int(time_from), "sortfield": "clock", "sortorder": "DESC", "limit": limit}
    if time_till is not None:
        params["time_till"] = int(time_till)
    rows = call("history.get", params)
    return sorted((int(r["clock"]), float(r["value"])) for r in rows)


def acknowledge(event_id, message: str, action: int = ACK_WITH_MESSAGE) -> list[str]:
    """Acknowledge one problem (or a list of them) with a message. Returns the event ids Zabbix confirms.

    action=MESSAGE_ONLY leaves the message without acknowledging again.
    """
    if not message.strip():
        raise ZabbixError("An acknowledgement needs a message.")
    ids = [str(e) for e in (event_id if isinstance(event_id, (list, tuple)) else [event_id])]
    result = call("event.acknowledge", {"eventids": ids, "action": action, "message": message.strip()})
    return [str(e) for e in result.get("eventids", [])]
