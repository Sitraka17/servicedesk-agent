"""Prepare the local demo Zabbix: one host per CI of the CMDB, trapper items, triggers, an API token.

  eval "$(python -m deploy.zabbix.seed)"      # run it from the repository root

It waits until the API answers, logs in with the default account of the official image (ZABBIX_USER
and ZABBIX_PASSWORD override it), creates what is missing and prints two export lines on stdout:
ZABBIX_URL and a fresh ZABBIX_TOKEN. The token is never written to a file. Progress goes to stderr.
A second run changes nothing except the token, which is issued again (the old one stops working).
"""

import argparse
import os
import re
import shlex
import sys
import time

from servicenow_mcp import store
from zabbix_mcp import client

from .checks import CHECKS

URL = os.environ.get("ZABBIX_URL", "http://127.0.0.1:8080")
USER = os.environ.get("ZABBIX_USER", "Admin")           # public default of the official image
PASSWORD = os.environ.get("ZABBIX_PASSWORD", "zabbix")  # same, change it on anything that is not a demo
GROUP = "Service desk demo"
TOKEN_NAME = "servicedesk-agent demo"
TOKEN_DAYS = 7
WAIT = 300  # seconds
# Zabbix 8.0 only takes trapper values from the server itself unless told otherwise, and Docker hands the
# connection over from its bridge address. Any sender is fine on the local demo, where the port is published
# on 127.0.0.1 only. For any other Zabbix the list has to be given, see trapper_hosts().
ANY_SENDER = "0.0.0.0/0,::/0"


def say(text: str):
    print(text, file=sys.stderr)


def trapper_hosts() -> str:
    """Who may send values to the demo items: ZABBIX_TRAPPER_HOSTS, or anybody when Zabbix is on this machine."""
    given = os.environ.get("ZABBIX_TRAPPER_HOSTS", "").strip()
    if given:
        return given
    if client.is_local(URL):
        return ANY_SENDER
    raise SystemExit(f"{URL} is not on this machine. Set ZABBIX_TRAPPER_HOSTS to the addresses that may send "
                     "values to the demo items, for example 10.0.0.5,192.168.1.0/24.")


def wait_for_api() -> str:
    """Poll apiinfo.version, which needs no login, until the frontend and its database are up."""
    say(f"Waiting for Zabbix at {URL}, up to {WAIT} s...")
    start = time.monotonic()
    while True:
        try:
            version = client.version()
            say(f"Zabbix {version} answered after {time.monotonic() - start:.0f} s.")
            return version
        except client.ZabbixError as exc:
            if time.monotonic() - start > WAIT:
                raise SystemExit(f"Zabbix did not answer within {WAIT} s. Last error: {exc}")
            time.sleep(3)


def login():
    """Wait for the database schema too: the frontend answers a little before a login can work."""
    start = time.monotonic()
    while True:
        try:
            os.environ["ZABBIX_TOKEN"] = client.call("user.login", {"username": USER, "password": PASSWORD})
            return
        except client.ZabbixError as exc:
            if "incorrect" in str(exc).lower() or time.monotonic() - start > WAIT:
                raise SystemExit(f"Cannot log in as {USER}: {exc}")
            time.sleep(10)  # slow on purpose, Zabbix blocks an account after five quick failures


def ensure_group() -> str:
    found = client.call("hostgroup.get", {"filter": {"name": [GROUP]}, "output": ["groupid"]})
    if found:
        return found[0]["groupid"]
    return client.call("hostgroup.create", {"name": GROUP})["groupids"][0]


def ensure_hosts(groupid: str) -> tuple[dict, int]:
    """One host per CI, tagged with what the CMDB knows about it. Returns host name -> host id."""
    names = [ci[0] for ci in store.CIS]
    ids = {h["host"]: h["hostid"] for h in client.call(
        "host.get", {"filter": {"host": names}, "output": ["hostid", "host"]})}
    created = 0
    for name, ci_class, environment, owner_group, *_ in store.CIS:
        if name not in ids:
            ids[name] = client.call("host.create", {
                "host": name, "groups": [{"groupid": groupid}],
                "tags": [{"tag": "class", "value": ci_class}, {"tag": "environment", "value": environment},
                         {"tag": "owner", "value": owner_group}],
            })["hostids"][0]
            created += 1
    return ids, created


def ensure_checks(host_ids: dict, senders: str) -> tuple[int, int]:
    """A trapper item (0 fine, 1 problem) and its trigger for every check that is not there yet."""
    items = {(i["hostid"], i["key_"]): i for i in client.call(
        "item.get", {"hostids": list(host_ids.values()), "output": ["itemid", "hostid", "key_", "trapper_hosts"]})}
    triggers = {(h["host"], t["description"]) for t in client.call(
        "trigger.get", {"hostids": list(host_ids.values()), "output": ["description"], "selectHosts": ["host"]})
        for h in t["hosts"]}
    new_items = new_triggers = 0
    for host, key, name, severity in CHECKS:
        item = items.get((host_ids[host], key))
        if item is None:
            client.call("item.create", {"hostid": host_ids[host], "name": name, "key_": key, "type": 2,
                                        "value_type": 3, "trapper_hosts": senders})  # trapper, numeric unsigned
            new_items += 1
        elif item.get("trapper_hosts") != senders:
            client.call("item.update", {"itemid": item["itemid"], "trapper_hosts": senders})
        if (host, name) not in triggers:
            client.call("trigger.create", {"description": name, "expression": f"last(/{host}/{key})=1",
                                           "priority": severity})
            new_triggers += 1
    return new_items, new_triggers


def fresh_token() -> str:
    expires = int(time.time()) + TOKEN_DAYS * 86400
    found = client.call("token.get", {"filter": {"name": [TOKEN_NAME]}, "output": ["tokenid"]})
    if found:
        tokenid = found[0]["tokenid"]
        client.call("token.update", {"tokenid": tokenid, "expires_at": expires})
    else:
        tokenid = client.call("token.create", {"name": TOKEN_NAME, "expires_at": expires})["tokenids"][0]
    return client.call("token.generate", [tokenid])[0]["token"]


def main():
    argparse.ArgumentParser(
        description="Prepare the local demo Zabbix and print the export lines for ZABBIX_URL and ZABBIX_TOKEN.",
        epilog="Settings come from the environment: ZABBIX_URL, ZABBIX_USER, ZABBIX_PASSWORD, ZABBIX_TRAPPER_HOSTS.",
    ).parse_args()
    senders = trapper_hosts()
    os.environ["ZABBIX_URL"] = URL
    try:
        client.api_url()  # a wrong address is not worth waiting for
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    wait_for_api()
    login()
    session = os.environ["ZABBIX_TOKEN"]
    try:
        host_ids, new_hosts = ensure_hosts(ensure_group())
        new_items, new_triggers = ensure_checks(host_ids, senders)
        say(f"{len(host_ids)} hosts ({new_hosts} new), {len(CHECKS)} checks ({new_items} items and "
            f"{new_triggers} triggers new) in the host group {GROUP!r}.")
        token = fresh_token()
    except client.ZabbixError as exc:
        raise SystemExit(str(exc))
    finally:
        # Never leave the login session open, also when a step above failed.
        os.environ["ZABBIX_TOKEN"] = session
        try:
            client.call("user.logout", [])
        except client.ZabbixError as exc:
            say(f"Could not log out: {exc}")
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise SystemExit("Zabbix did not return a token of 64 hexadecimal characters, nothing is printed.")
    say(f"API token {TOKEN_NAME!r} is valid for {TOKEN_DAYS} days. Load the two lines below with eval.")
    print(f"export ZABBIX_URL={shlex.quote(URL)}")
    print(f"export ZABBIX_TOKEN={shlex.quote(token)}")


if __name__ == "__main__":
    main()
