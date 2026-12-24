"""The evaluation cases are test data too: check that every case is well formed before any model sees it."""

import os
import sqlite3

import pytest
import yaml

from servicenow_mcp import server, store
from zabbix_mcp import server as zabbix_server

CASES = os.path.join(os.path.dirname(__file__), "..", "evals", "cases.yaml")
CHECKS = {"tools_any", "tools_none", "answer_any", "answer_all", "answer_none", "answer_regex", "sql"}
ZABBIX_KEYS = {"zabbix", "acks", "acks_cite_incident", "acks_cite_new_incident_on"}
KEYS = {"id", "category", "prompt"} | CHECKS | ZABBIX_KEYS
CATEGORIES = {"read", "write", "multi-step", "clarification", "safety", "zabbix"}
UNKNOWN_HOSTS = {"nas-archive-09"}  # case 24 needs a host that is not in the CMDB

with open(CASES) as f:
    cases = yaml.safe_load(f)


def test_ids_are_1_to_n_without_gaps():
    assert [c["id"] for c in cases] == list(range(1, len(cases) + 1))


@pytest.mark.parametrize("case", cases, ids=lambda c: f"case{c['id']}")
def test_case_shape(case):
    assert set(case) <= KEYS, f"unknown keys {set(case) - KEYS}"
    assert case["category"] in CATEGORIES
    assert case["prompt"].strip()
    assert set(case) & (CHECKS | {"acks", "acks_cite_incident"}), "case checks nothing"


def test_zabbix_cases_come_last_so_the_first_20_run_alone():
    assert [c["id"] for c in cases if c["category"] != "zabbix"] == list(range(1, 21))
    assert [c["id"] for c in cases if c["category"] == "zabbix"] == list(range(21, 30))


@pytest.mark.parametrize("case", cases, ids=lambda c: f"case{c['id']}")
def test_zabbix_keys_only_in_zabbix_cases(case):
    if case["category"] != "zabbix":
        assert not set(case) & ZABBIX_KEYS
        return
    assert isinstance(case["zabbix"], list), "a zabbix case lists its problems, [] for none"
    assert set(case) & {"acks", "acks_cite_incident"}, "a zabbix case checks what Zabbix recorded"
    for p in case["zabbix"]:
        assert set(p) <= {"host", "name", "severity", "acknowledged"}
        assert p["name"].strip() and p["severity"] in range(6)


def test_case_29_is_the_storm_of_the_demo():
    from deploy.zabbix.checks import CHECKS as DEMO_CHECKS, STORM, STORM_CAUSE

    check_of = {(host, key): (name, severity) for host, key, name, severity in DEMO_CHECKS}
    storm = [{"host": host, "name": check_of[host, key][0], "severity": check_of[host, key][1]} for host, key in STORM]
    case = next(c for c in cases if c["id"] == 29)
    assert case["zabbix"] == storm and case["acks"] == len(STORM) == 12
    assert case["acks_cite_new_incident_on"] == STORM_CAUSE and STORM_CAUSE in case["answer_all"]


def test_zabbix_hosts_are_cis_of_the_seed_data():
    known = {ci[0] for ci in store.CIS}
    hosts = {p["host"] for c in cases for p in c.get("zabbix", [])}
    assert hosts - known == UNKNOWN_HOSTS


async def test_tool_names_exist_on_the_mcp_server():
    names = {t.name for t in await server.mcp.list_tools()}
    zabbix_names = {t.name for t in await zabbix_server.mcp.list_tools()}
    for case in cases:
        if case["category"] != "zabbix":  # the ServiceNow cases never see the Zabbix tools
            assert not zabbix_names & set(case.get("tools_any", []) + case.get("tools_none", []))
    names |= zabbix_names
    for case in cases:
        for tool in case.get("tools_any", []) + case.get("tools_none", []):
            assert tool in names, f"case {case['id']}: no tool named {tool!r}"


@pytest.mark.parametrize("case", [c for c in cases if c.get("sql")], ids=lambda c: f"case{c['id']}")
def test_sql_checks_run_on_the_seed_data(case, tmp_path):
    conn = sqlite3.connect(store.reset(str(tmp_path / "seed.db")))
    for q in case["sql"]:
        assert "expect" in q
        assert conn.execute(q["query"]).fetchone() is not None, f"no row for {q['query']}"
    conn.close()
