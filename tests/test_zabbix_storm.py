"""The storm of deploy/zabbix/checks.py through the fake Zabbix and the sync: the measured numbers, with and without folding."""

import pytest

from deploy.zabbix.checks import CHECKS, STORM, STORM_CAUSE
from servicenow_mcp import server, store
from tests.fake_zabbix import TOKEN, FakeZabbix
from tests.test_zabbix_sync import snapshot
from zabbix_mcp import sync

CHECK_OF = {(host, key): (name, severity) for host, key, name, severity in CHECKS}


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "snow.db"))
    store.reset()


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


def raise_checks(zabbix, checks):
    return {(host, key): zabbix.add_problem(host, *CHECK_OF[host, key]) for host, key in checks}


def touched(result):
    return {a["incident"] for a in result["actions"] if a["action"] in ("created", "noted")}


def test_the_storm_is_twelve_problems_on_five_servers_around_one_cause():
    assert len(STORM) == 12 and len({host for host, _key in STORM}) == 5
    others = {host for host, _key in STORM} - {STORM_CAUSE}
    assert all(STORM_CAUSE in server.get_ci_dependencies(h)["depends_on"] for h in others)


def test_storm_folded_twelve_problems_one_incident(zabbix):
    raise_checks(zabbix, STORM)
    result = sync.run()
    assert result["summary"] == {"problems_in": 12, "incidents_created": 1, "incidents_updated": 0, "folded": 10,
                                 "to_acknowledge": 12, "acknowledged": 12, "unmatched": 0,
                                 "cleared": 0, "acknowledgements_failed": 0}
    assert touched(result) == {"INC0010009"}
    inc = server.get_incident("INC0010009")
    assert (inc["ci"], inc["priority"], inc["assigned_group"]) == (STORM_CAUSE, 1, "DBA-Team")
    assert inc["short_description"] == "Database server is unreachable (probable root cause, 12 alerts on 5 servers)"
    assert inc["description"].splitlines()[0] == (
        "Probable root cause: db-prod-01. 12 new alerts on 5 servers, and the 4 other servers depend on "
        "db-prod-01 in the CMDB, directly or through another server. This comes from a dependency rule, "
        "not from a diagnosis: check db-prod-01 first.")
    for _host, _key in STORM:
        assert CHECK_OF[_host, _key][0] in inc["description"]
    assert len(server.search_incidents(open_only=False, limit=100)) == 9
    # all twelve acknowledged with the root incident, in one call to Zabbix
    assert zabbix.calls.count("event.acknowledge") == 1
    assert len(zabbix.acknowledgements) == 12 and all("INC0010009" in a["message"] for a in zabbix.acknowledgements)
    assert all(p["acknowledged"] == "1" for p in zabbix.problems)
    assert sync.render(result).splitlines()[-1] == (
        "12 problems in, 1 incidents created, 0 updated, 10 problems folded as symptoms of a probable root cause, "
        "12 of 12 problems acknowledged, 0 on hosts missing from the CMDB.")


def test_storm_without_folding_one_per_server(zabbix):
    raise_checks(zabbix, STORM)
    result = sync.run(fold=False)
    assert result["summary"] == {"problems_in": 12, "incidents_created": 1, "incidents_updated": 4, "folded": 0,
                                 "to_acknowledge": 12, "acknowledged": 12, "unmatched": 0,
                                 "cleared": 0, "acknowledgements_failed": 0}
    # five incidents touched: one opened on db-prod-03, the open ones of the four other servers get a note
    assert touched(result) == {"INC0010001", "INC0010003", "INC0010004", "INC0010005", "INC0010009"}
    assert server.get_incident("INC0010009")["ci"] == "db-prod-03"
    assert zabbix.calls.count("event.acknowledge") == 5


def test_no_fold_flag_on_the_command_line(zabbix, monkeypatch, capsys):
    raise_checks(zabbix, STORM)
    monkeypatch.setattr("sys.argv", ["sync", "--no-fold"])
    sync.main()
    assert capsys.readouterr().out.splitlines()[-1].startswith("12 problems in, 1 incidents created, 4 updated, 0 problems folded")


def test_second_run_on_the_storm_changes_nothing(zabbix):
    raise_checks(zabbix, STORM)
    sync.run()
    before, acks = snapshot(), list(zabbix.acknowledgements)
    second = sync.run()
    assert second["actions"] == [] and second["acknowledgements"] == [] and second["summary"]["problems_in"] == 0
    assert snapshot() == before and zabbix.acknowledgements == acks


def test_dry_run_shows_the_folding_and_writes_nothing(zabbix):
    raise_checks(zabbix, STORM)
    before = snapshot()
    result = sync.run(dry_run=True)
    assert snapshot() == before and zabbix.acknowledgements == [] and "event.acknowledge" not in zabbix.calls
    assert result["summary"]["folded"] == 10 and result["summary"]["incidents_created"] == 1
    text = sync.render(result)
    assert ("Folding: 10 problems on app-payroll-01, db-prod-03, mail-ex-01, web-portal-01 would go to "
            "INC0010009 on db-prod-01") in text
    assert "10 problems would be folded as symptoms of a probable root cause, 12 problems would be acknowledged" in text
    assert sync.run()["summary"]["acknowledged"] == 12


def test_symptoms_one_sync_after_the_root_join_its_incident(zabbix):
    root = [c for c in STORM if c[0] == STORM_CAUSE]
    raise_checks(zabbix, root)
    first = sync.run()
    assert touched(first) == {"INC0010003"} and first["summary"]["folded"] == 0  # the root alone: ordinary rule
    raise_checks(zabbix, [c for c in STORM if c[0] != STORM_CAUSE])
    second = sync.run()
    assert second["summary"]["problems_in"] == 10 and second["summary"]["folded"] == 10
    assert (second["summary"]["incidents_created"], second["summary"]["incidents_updated"]) == (0, 1)
    assert touched(second) == {"INC0010003"}
    assert len(server.search_incidents(open_only=False, limit=100)) == 8
    assert all("INC0010003" in a["message"] for a in zabbix.acknowledgements)
    assert zabbix.calls.count("event.acknowledge") == 2  # one per run


def test_a_failed_acknowledgement_of_the_storm_is_caught_up(zabbix, monkeypatch):
    raise_checks(zabbix, STORM)

    def broken(event_id, message, action=None):
        raise sync.client.ZabbixError("Zabbix went away")

    with monkeypatch.context() as m:
        m.setattr(sync.client, "acknowledge", broken)
        assert sync.run()["summary"]["acknowledgements_failed"] == 1
    result = sync.run()
    assert result["summary"]["acknowledged"] == 12 and touched(result) == set()
    assert len(server.search_incidents(open_only=False, limit=100)) == 9


def test_recoveries_one_note_per_run_and_nothing_resolved(zabbix):
    events = raise_checks(zabbix, STORM)
    sync.run()
    for check in [c for c in STORM if c[0] in ("app-payroll-01", "mail-ex-01")]:
        zabbix.resolve(events[check])
    result = sync.run()
    assert result["summary"]["cleared"] == 5 and result["summary"]["problems_in"] == 0
    notes = server.get_incident("INC0010009")["work_notes"].splitlines()
    assert len(notes) == 1 and "Symptoms cleared: 5 alert(s) on 2 server(s)" in notes[0]
    assert notes[0].endswith("7 alert(s) still firing on this incident.")
    # the database comes back, the portal and the replica still complain
    for check in [c for c in STORM if c[0] == STORM_CAUSE]:
        zabbix.resolve(events[check])
    sync.run()
    inc = server.get_incident("INC0010009")
    assert inc["state"] == "New" and "Nothing is firing on db-prod-01 itself anymore, but 5 symptom alert(s)" in inc["work_notes"]
    assert sync.run()["actions"] == []
