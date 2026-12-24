import sqlite3

import pytest

from servicenow_mcp import server, store
from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import sync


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


def snapshot():
    """Everything the sync could change in the incident database."""
    conn = sqlite3.connect(store.db_path())
    rows = [conn.execute("SELECT * FROM incidents ORDER BY 1").fetchall(),
            conn.execute("SELECT * FROM alerts ORDER BY 1").fetchall()]
    conn.close()
    return rows


def by_action(result, name):
    return [a for a in result["actions"] if a["action"] == name]


def three_problems(zabbix):
    """Two on db-prod-03 (no open incident), one on web-portal-01 (INC0010005 is open on it)."""
    return [
        zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5),
        zabbix.add_problem("db-prod-03", "Disk /var 95 % full", severity=3),
        zabbix.add_problem("web-portal-01", "Nginx: 5xx error rate above 20 %", severity=4),
    ]


def test_problems_are_grouped_by_server(zabbix):
    three_problems(zabbix)
    result = sync.run()
    created = by_action(result, "created")
    assert [(a["ci"], a["incident"]) for a in created] == [("db-prod-03", "INC0010009")]
    assert sorted(created[0]["alerts"]) == ["Disk /var 95 % full", "PostgreSQL is not answering"]
    assert [a["incident"] for a in by_action(result, "noted")] == ["INC0010005"]
    inc = server.get_incident("INC0010009")
    assert inc["priority"] == 1 and inc["assigned_group"] == "DBA-Team"
    assert inc["short_description"] == "PostgreSQL is not answering (+1 other alert)"
    assert "2026-12-24 03:12" in inc["description"]
    assert result["summary"] == {"problems_in": 3, "incidents_created": 1, "incidents_updated": 1, "folded": 0,
                                 "to_acknowledge": 3, "acknowledged": 3, "unmatched": 0,
                                 "cleared": 0, "acknowledgements_failed": 0}


def test_every_problem_is_acknowledged_with_its_incident_number(zabbix):
    db1, db2, web = three_problems(zabbix)
    sync.run()
    message_of = {a["eventid"]: a["message"] for a in zabbix.acknowledgements}
    assert set(message_of) == {db1, db2, web}
    assert "INC0010009" in message_of[db1] and "INC0010009" in message_of[db2]
    assert "INC0010005" in message_of[web]
    assert all(p["acknowledged"] == "1" for p in zabbix.problems)


def test_second_run_changes_nothing(zabbix):
    three_problems(zabbix)
    sync.run()
    before, acks = snapshot(), list(zabbix.acknowledgements)
    second = sync.run()
    assert second["actions"] == [] and second["acknowledgements"] == []
    assert second["summary"]["problems_in"] == 0
    assert snapshot() == before and zabbix.acknowledgements == acks


def test_dry_run_writes_nothing_anywhere(zabbix):
    three_problems(zabbix)
    before = snapshot()
    result = sync.run(dry_run=True)
    assert snapshot() == before
    assert zabbix.acknowledgements == [] and "event.acknowledge" not in zabbix.calls
    # same plan as the real run, numbers included
    assert by_action(result, "created")[0]["incident"] == "INC0010009"
    assert result["summary"] == {"problems_in": 3, "incidents_created": 1, "incidents_updated": 1, "folded": 0,
                                 "to_acknowledge": 3, "acknowledged": 0, "unmatched": 0,
                                 "cleared": 0, "acknowledgements_failed": 0}
    assert "nothing was written" in sync.render(result)
    assert sync.run()["summary"]["acknowledged"] == 3  # and the real run still has everything to do


def test_dry_run_leaves_the_database_setting_alone(zabbix, monkeypatch, tmp_path):
    path = store.db_path()
    sync.run(dry_run=True)
    assert store.db_path() == path
    missing = str(tmp_path / "not-created-yet.db")
    monkeypatch.setenv("SNOW_DB", missing)
    sync.run(dry_run=True)
    assert store.db_path() == missing and not (tmp_path / "not-created-yet.db").exists()


def test_unknown_host_gets_no_incident_and_no_acknowledgement(zabbix):
    ghost = zabbix.add_problem("ghost-srv-99", "Host unreachable", severity=4)
    known = zabbix.add_problem("mail-relay-02", "Postfix: mail queue above 5000 messages", severity=3)
    before = len(server.search_incidents(open_only=False, limit=100))
    result = sync.run()
    assert by_action(result, "unmatched")[0]["host"] == "ghost-srv-99"
    assert result["summary"]["unmatched"] == 1 and result["summary"]["acknowledged"] == 1
    assert [a["eventid"] for a in zabbix.acknowledgements] == [known]
    assert len(server.search_incidents(open_only=False, limit=100)) == before + 1
    # it stays visible in Zabbix and is reported again, still without any write
    again = sync.run()
    assert [a["action"] for a in again["actions"]] == ["unmatched"] and again["acknowledgements"] == []
    assert [p["acknowledged"] for p in zabbix.problems if p["eventid"] == ghost] == ["0"]


def test_min_severity_leaves_the_small_problems_alone(zabbix):
    three_problems(zabbix)
    result = sync.run(min_severity=4)
    assert result["summary"]["problems_in"] == 2
    assert [p["name"] for p in zabbix.problems if p["acknowledged"] == "0"] == ["Disk /var 95 % full"]


def test_a_failed_acknowledgement_is_caught_up_on_the_next_run(zabbix, monkeypatch):
    three_problems(zabbix)
    def broken(event_id, message, action=None):
        raise sync.client.ZabbixError("Zabbix went away")

    with monkeypatch.context() as m:
        m.setattr(sync.client, "acknowledge", broken)
        failed = sync.run()
    # the incidents are written, so the run reports them and says which acknowledgements are missing
    assert by_action(failed, "created")[0]["incident"] == "INC0010009"
    assert [a["error"] for a in failed["acknowledgements"]] == ["Zabbix went away"] * 2
    assert failed["summary"]["acknowledged"] == 0 and failed["summary"]["acknowledgements_failed"] == 2
    assert "2 acknowledgements failed" in sync.render(failed)
    assert zabbix.acknowledgements == [] and len(server.search_incidents(ci="db-prod-03")) == 1
    result = sync.run()
    assert by_action(result, "created") == [] and by_action(result, "noted") == []
    assert result["summary"]["acknowledged"] == 3
    assert len(server.search_incidents(ci="db-prod-03")) == 1
    assert "INC0010009" in zabbix.acknowledgements[0]["message"]


def test_one_failed_acknowledgement_does_not_stop_the_others(zabbix, monkeypatch, capsys):
    three_problems(zabbix)
    real = sync.client.acknowledge
    def flaky(event_id, message, action=sync.client.ACK_WITH_MESSAGE):
        if "INC0010009" in message:
            raise sync.client.ZabbixError("Zabbix went away")
        return real(event_id, message, action)

    monkeypatch.setattr(sync.client, "acknowledge", flaky)
    monkeypatch.setattr("sys.argv", ["sync"])
    with pytest.raises(SystemExit) as stop:
        sync.main()
    assert stop.value.code == 1
    out = capsys.readouterr().out
    assert '"action": "created"' in out and "1 of 3 problems acknowledged" in out and "Zabbix went away" in out
    assert ["INC0010005" in a["message"] for a in zabbix.acknowledgements] == [True]


def test_resolved_then_firing_again_is_written_on_the_incident(zabbix):
    event = zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5)
    sync.run()
    trigger = zabbix.resolve(event)
    cleared = sync.run()
    assert [(a["action"], a["incident"]) for a in cleared["actions"]] == [("cleared", "INC0010009")]
    assert cleared["summary"]["cleared"] == 1 and cleared["summary"]["problems_in"] == 0
    assert "1 checks cleared" in sync.render(cleared)
    assert "Alert cleared: PostgreSQL is not answering" in server.get_incident("INC0010009")["work_notes"]
    assert sync.run()["actions"] == []  # cleared once, not on every run

    again = zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5, trigger_id=trigger)
    result = sync.run()
    assert [(a["action"], a["incident"]) for a in result["actions"]] == [("noted", "INC0010009")]
    assert "New alerts on db-prod-03" in server.get_incident("INC0010009")["work_notes"]
    assert zabbix.acknowledgements[-1]["eventid"] == again
    assert len(server.search_incidents(ci="db-prod-03")) == 1


def test_dry_run_shows_the_cleared_checks_without_writing(zabbix):
    event = zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5)
    sync.run()
    zabbix.resolve(event)
    before = snapshot()
    assert sync.run(dry_run=True)["summary"]["cleared"] == 1
    assert snapshot() == before


def test_a_problem_acknowledged_by_hand_still_gets_its_incident(zabbix):
    event = zabbix.add_problem("mail-relay-02", "Postfix: mail queue above 5000 messages", severity=4,
                               acknowledged=True)
    result = sync.run()
    assert [(a["ci"], a["incident"]) for a in by_action(result, "created")] == [("mail-relay-02", "INC0010009")]
    assert result["summary"]["problems_in"] == 1 and result["summary"]["acknowledged"] == 1
    # already acknowledged: it only gets the message with the incident number
    assert zabbix.acknowledgements == [{"eventid": event, "action": sync.client.MESSAGE_ONLY,
                                        "message": sync.message_for("INC0010009")}]
    second = sync.run()
    assert second["actions"] == [] and second["summary"]["problems_in"] == 0
    assert len(zabbix.acknowledgements) == 1


def test_suppressed_problems_are_left_alone(zabbix):
    tracked = zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5)
    sync.run()
    zabbix.add_problem("mail-relay-02", "Postfix: mail queue above 5000 messages", suppressed=True)
    next(p for p in zabbix.problems if p["eventid"] == tracked)["suppressed"] = "1"  # maintenance starts
    result = sync.run()
    # no incident for the host in maintenance, and the tracked check is not taken for a cleared one
    assert result["actions"] == [] and result["acknowledgements"] == []
    assert server.search_incidents(ci="mail-relay-02") == []


def test_same_alert_key_as_the_webhook(zabbix):
    event = zabbix.add_problem("mail-relay-02", "Postfix: mail queue above 5000 messages")
    alert = sync.to_alerts(sync.client.open_problems())[0]
    assert alert.key == f"zabbix:{int(event) + 1}:mail-relay-02" and alert.source == "zabbix" and alert.firing


def test_render_shows_the_measured_numbers(zabbix):
    three_problems(zabbix)
    text = sync.render(sync.run())
    assert text.splitlines()[-1] == ("3 problems in, 1 incidents created, 1 updated, "
                                     "0 problems folded as symptoms of a probable root cause, "
                                     "3 of 3 problems acknowledged, 0 on hosts missing from the CMDB.")


def test_the_root_fires_again_and_is_acknowledged_with_the_storm_incident(zabbix):
    """A priority 3 storm: the storm incident and the person's ticket on the root (INC0010003) are both P3."""
    root = zabbix.add_problem("db-prod-01", "Queries are slow", severity=3)
    zabbix.add_problem("app-payroll-01", "Payroll is slow", severity=3)
    zabbix.add_problem("web-portal-01", "Portal is slow", severity=3)
    assert [(a["action"], a["incident"]) for a in sync.run()["actions"]] == [("created", "INC0010009")]
    trigger = zabbix.resolve(root)
    sync.run()
    again = zabbix.add_problem("db-prod-01", "Queries are slow", severity=3, trigger_id=trigger)
    result = sync.run()
    assert [(a["action"], a["ci"], a["incident"]) for a in result["actions"]] == [("noted", "db-prod-01", "INC0010009")]
    assert zabbix.acknowledgements[-1] == {"eventid": again, "action": sync.client.ACK_WITH_MESSAGE,
                                           "message": sync.message_for("INC0010009")}
    assert server.get_incident("INC0010003")["work_notes"] == ""
    # a symptom that comes after that still finds the storm incident
    late = zabbix.add_problem("db-prod-03", "Replica is late", severity=3)
    result = sync.run()
    assert [(a["action"], a["incident"], a["folded"]) for a in result["actions"]] == [("noted", "INC0010009", 1)]
    assert zabbix.acknowledgements[-1]["eventid"] == late and "INC0010009" in zabbix.acknowledgements[-1]["message"]


def test_checks_that_clear_after_a_person_resolved_the_incident_add_no_note(zabbix):
    events = [zabbix.add_problem("db-prod-01", "Database server is unreachable", severity=5),
              zabbix.add_problem("app-payroll-01", "Payroll cannot connect", severity=4),
              zabbix.add_problem("web-portal-01", "Portal returns HTTP 5xx", severity=4)]
    sync.run()
    server.update_incident("INC0010009", state="Resolved", resolution_note="Database restarted.")
    notes = server.get_incident("INC0010009")["work_notes"]
    for event in events:
        zabbix.resolve(event)
    result = sync.run()
    assert [(a["action"], a["detail"]) for a in result["actions"]] == [
        ("cleared", "incident already resolved, no note added")] * 3
    inc = server.get_incident("INC0010009")
    assert inc["work_notes"] == notes and inc["state"] == "Resolved"
    assert sync.run()["actions"] == []  # marked resolved once, not on every run


def test_folding_does_not_see_a_root_that_the_filters_leave_out(zabbix):
    """A known limit, written in the module docstring: the root must be among the problems the sync takes."""
    zabbix.add_problem("db-prod-01", "Database server is unreachable", severity=2)
    zabbix.add_problem("db-prod-03", "Replication is broken", severity=4)
    zabbix.add_problem("app-payroll-01", "Payroll cannot connect", severity=4)
    result = sync.run(min_severity=3, dry_run=True)
    assert result["summary"]["folded"] == 0 and len(result["actions"]) == 2
    assert sync.run(dry_run=True)["summary"]["folded"] == 2
