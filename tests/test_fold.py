"""The folding rule: one incident on the probable root cause when the servers that depend on it alert with it."""

import pytest

from deploy.zabbix.checks import STORM, STORM_CAUSE
from servicenow_mcp import alerts, server, store
from servicenow_mcp.alerts import Alert, probable_roots

SEED = {}
for _child, _parent in store.RELATIONS:
    SEED.setdefault(_child, set()).add(_parent)
STORM_HOSTS = {host for host, _key in STORM}


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "snow.db"))
    store.reset()


def firing(host, name, severity=3, on=True):
    return Alert("zabbix", f"zabbix:{name}:{host}", host, name, severity, on, name, "2026-12-24 03:12")


def cleared(host, name):
    return firing(host, name, on=False)


def by_action(actions, name):
    return [a for a in actions if a["action"] == name]


def incident_count():
    return len(server.search_incidents(open_only=False, limit=100))


def relate(*pairs):
    with store.connect() as conn:
        conn.executemany("INSERT OR IGNORE INTO cmdb_rel VALUES (?,?)", pairs)


def storm(*hosts):
    return [firing(h, f"{h} is in trouble") for h in hosts]


# the rule alone


def test_the_storm_of_the_demo_has_one_root():
    assert probable_roots(STORM_HOSTS, SEED) == {
        STORM_CAUSE: ["app-payroll-01", "db-prod-03", "mail-ex-01", "web-portal-01"]}


def test_the_root_must_alert_itself():
    assert probable_roots(STORM_HOSTS - {STORM_CAUSE}, SEED) == {}


def test_one_symptom_server_is_below_the_threshold():
    assert alerts.FOLD_MIN_SYMPTOM_HOSTS == 2
    assert probable_roots({"db-prod-01", "db-prod-03"}, SEED) == {}
    assert probable_roots({"db-prod-01", "db-prod-03", "mail-ex-01"}, SEED) == {"db-prod-01": ["db-prod-03", "mail-ex-01"]}


def test_a_two_level_chain_goes_to_the_top_also_through_a_quiet_server():
    assert probable_roots({"db-prod-01", "mail-ex-01", "mail-relay-02"}, SEED) == {
        "db-prod-01": ["mail-ex-01", "mail-relay-02"]}
    # mail-ex-01 is quiet: the relay still depends on the database through it
    assert probable_roots({"db-prod-01", "db-prod-03", "mail-relay-02"}, SEED) == {
        "db-prod-01": ["db-prod-03", "mail-relay-02"]}


def test_servers_without_a_relation_are_never_folded():
    assert probable_roots({"db-prod-01", "test-srv-07", "fw-pa-01", "vpn-gw-02"}, SEED) == {}
    assert probable_roots(set(), SEED) == {} and probable_roots({"a", "b", "c"}, {}) == {}


def test_two_independent_storms_give_two_roots():
    depends_on = {"a1": {"a"}, "a2": {"a"}, "b1": {"b"}, "b2": {"b"}}
    assert probable_roots({"a", "a1", "a2", "b", "b1", "b2", "c"}, depends_on) == {"a": ["a1", "a2"], "b": ["b1", "b2"]}


def test_two_alerting_parents_with_a_common_alerting_ancestor_go_to_that_ancestor():
    depends_on = {"p1": {"top"}, "p2": {"top"}, "child": {"p1", "p2"}}
    assert probable_roots({"top", "p1", "p2", "child"}, depends_on) == {"top": ["child", "p1", "p2"]}


def test_two_independent_alerting_parents_nearest_wins_then_the_name():
    depends_on = {"child": {"near", "mid"}, "mid": {"far"}, "n1": {"near"}, "f1": {"far"}, "f2": {"far"}}
    # far is two hops away, near is one: the child goes to near
    assert probable_roots({"near", "far", "child", "n1", "f1", "f2"}, depends_on) == {
        "far": ["f1", "f2"], "near": ["child", "n1"]}
    # same distance: the name that sorts first, an arbitrary but stable choice
    tie = {"child": {"alpha", "beta"}, "a1": {"alpha"}, "b1": {"beta"}, "b2": {"beta"}}
    assert probable_roots({"alpha", "beta", "child", "a1", "b1", "b2"}, tie) == {
        "alpha": ["a1", "child"], "beta": ["b1", "b2"]}


def test_a_cycle_ends_and_names_no_root():
    loop = {"a": {"b"}, "b": {"c"}, "c": {"a"}}
    assert store.ancestors("a", loop) == {"b": 1, "c": 2}
    assert probable_roots({"a", "b", "c"}, loop) == {}
    # a cycle below a real root is folded on that root
    loop["a"] = {"b", "root"}
    assert probable_roots({"a", "b", "c", "root"}, loop) == {"root": ["a", "b", "c"]}


# the rule in ingest


def test_storm_gives_one_incident_on_the_root_with_everything_in_it():
    batch = [firing("db-prod-01", "Database server is unreachable", 1),
             firing("db-prod-01", "Database is not accepting connections", 2),
             firing("web-portal-01", "Customer portal returns HTTP 5xx", 2),
             firing("web-portal-01", "Response time above 5 s", 4),
             firing("db-prod-03", "Replication from db-prod-01 is broken", 2)]
    actions = alerts.ingest(batch)
    assert [(a["action"], a["ci"], a["incident"], a["folded"]) for a in actions] == [("created", "db-prod-01", "INC0010009", 3)]
    assert actions[0]["probable_root_cause"] and list(actions[0]["symptoms"]) == ["db-prod-03", "web-portal-01"]
    assert incident_count() == 9
    inc = server.get_incident("INC0010009")
    assert (inc["ci"], inc["priority"], inc["assigned_group"], inc["caller"]) == ("db-prod-01", 1, "DBA-Team", "monitoring")
    assert inc["short_description"] == "Database server is unreachable (probable root cause, 5 alerts on 3 servers)"
    text = inc["description"]
    assert text.startswith("Probable root cause: db-prod-01.") and "dependency rule, not from a diagnosis" in text
    # the root's own alerts first, then the symptoms by server
    order = [text.index(s) for s in ("Alerts on db-prod-01:", "Database server is unreachable", "Symptoms on",
                                     "db-prod-03:", "Replication from", "web-portal-01:", "Customer portal")]
    assert order == sorted(order)
    assert "INC0010003 (Slow queries on db-prod-01)" in text.splitlines()[-1]
    # the tickets that people opened before are left alone
    assert server.get_incident("INC0010003")["work_notes"] == "" and server.get_incident("INC0010005")["work_notes"] == ""
    # every alert is tracked on the one incident, under its own server
    tracked = server.list_alerts()
    assert len(tracked) == 5 and {a["incident"] for a in tracked} == {"INC0010009"}
    assert len(server.list_alerts(ci="web-portal-01")) == 2


def test_fold_off_gives_one_incident_per_server():
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03", "web-portal-01", "mail-relay-02"), fold=False)
    assert sorted((a["action"], a["ci"]) for a in actions) == [
        ("created", "db-prod-03"), ("created", "mail-relay-02"), ("noted", "db-prod-01"), ("noted", "web-portal-01")]
    assert not any("probable_root_cause" in a for a in actions)


def test_servers_that_do_not_depend_on_the_root_keep_their_own_incident():
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03", "mail-ex-01", "vpn-gw-02", "test-srv-07", "ghost-99"))
    assert [(a["ci"], a["incident"]) for a in by_action(actions, "created")] == [("db-prod-01", "INC0010009")]
    assert sorted((a["ci"], a["incident"]) for a in by_action(actions, "noted")) == [
        ("test-srv-07", "INC0010007"), ("vpn-gw-02", "INC0010002")]
    assert by_action(actions, "unmatched")[0]["host"] == "ghost-99"


def test_below_the_threshold_nothing_changes():
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03"))
    assert sorted((a["action"], a["ci"], a["incident"]) for a in actions) == [
        ("created", "db-prod-03", "INC0010009"), ("noted", "db-prod-01", "INC0010003")]


def test_two_independent_storms_in_one_batch_give_two_incidents():
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01") + storm("fw-pa-01", "vpn-gw-02"))
    # the firewall has one symptom server only, so that side stays one incident per server
    assert [a["ci"] for a in actions if a.get("probable_root_cause")] == ["db-prod-01"]
    relate(("mail-relay-02", "fw-pa-01"))
    store_before = incident_count()
    more = alerts.ingest(storm("mail-relay-02"))
    assert [(a["action"], a["ci"], a["folded"]) for a in more] == [("noted", "fw-pa-01", 1)]
    assert incident_count() == store_before


def test_two_storms_at_once_each_on_its_root():
    relate(("mail-relay-02", "fw-pa-01"), ("test-srv-07", "fw-pa-01"))
    with store.connect() as conn:
        conn.execute("DELETE FROM cmdb_rel WHERE child = 'mail-relay-02' AND parent = 'mail-ex-01'")
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01", "fw-pa-01", "mail-relay-02", "test-srv-07"))
    assert [(a["action"], a["ci"], sorted(a["symptoms"])) for a in actions] == [
        ("created", "db-prod-01", ["app-payroll-01", "db-prod-03"]),
        ("created", "fw-pa-01", ["mail-relay-02", "test-srv-07"])]
    assert actions[0]["incident"] != actions[1]["incident"]


def test_a_server_with_two_alerting_parents_goes_to_one_incident_only():
    relate(("web-portal-01", "fw-pa-01"), ("vpn-gw-02", "fw-pa-01"), ("mail-relay-02", "fw-pa-01"))
    actions = alerts.ingest(storm("db-prod-01", "fw-pa-01", "web-portal-01", "db-prod-03", "vpn-gw-02", "mail-ex-01"))
    folded = {a["ci"]: sorted(a["symptoms"]) for a in actions if a.get("probable_root_cause")}
    # both are one hop away: db-prod-01 sorts before fw-pa-01. The firewall is left with one symptom server.
    assert folded == {"db-prod-01": ["db-prod-03", "mail-ex-01", "web-portal-01"]}
    assert len(server.list_alerts(ci="web-portal-01")) == 1


def test_a_cycle_in_the_cmdb_does_not_hang_and_falls_back_to_one_per_server():
    relate(("db-prod-01", "db-prod-03"))  # now db-prod-01 <-> db-prod-03
    actions = alerts.ingest(storm("db-prod-01", "db-prod-03"))
    assert sorted(a["ci"] for a in actions) == ["db-prod-01", "db-prod-03"]
    assert not any("probable_root_cause" in a for a in actions)


def test_the_root_reuses_its_alert_incident_and_takes_the_highest_severity():
    with store.connect() as conn:
        conn.execute("UPDATE incidents SET state = 'Resolved', resolution_note = 'x' WHERE ci = 'db-prod-01'")
    first = alerts.ingest([firing("db-prod-01", "Disk space below 10 %", 3)])
    assert [(a["action"], a["incident"]) for a in first] == [("created", "INC0010009")]
    actions = alerts.ingest([firing("db-prod-01", "Database is not accepting connections", 2),
                             firing("db-prod-03", "Replication is broken", 2), firing("mail-ex-01", "Journal unreachable", 1)])
    assert [(a["action"], a["incident"], a["folded"]) for a in actions] == [("noted", "INC0010009", 2)]
    inc = server.get_incident("INC0010009")
    assert inc["priority"] == 1 and "Probable root cause: db-prod-01" in inc["work_notes"]
    assert incident_count() == 9


def test_symptoms_that_arrive_later_join_the_root_incident():
    alerts.ingest([firing("db-prod-01", "Database server is unreachable", 1)])  # a note on INC0010003, as before
    assert server.list_alerts(ci="db-prod-01")[0]["incident"] == "INC0010003"
    actions = alerts.ingest(storm("db-prod-03", "app-payroll-01", "mail-ex-01"))
    assert [(a["action"], a["ci"], a["incident"], a["alerts"], a["folded"]) for a in actions] == [
        ("noted", "db-prod-01", "INC0010003", [], 3)]
    inc = server.get_incident("INC0010003")
    assert inc["priority"] == 1  # was 3: the storm takes the highest severity, the root's earlier alert included
    assert "none new, the earlier ones are on this incident already" in inc["work_notes"]
    assert incident_count() == 8 and server.get_incident("INC0010001")["work_notes"] == ""
    # sent again: counters only
    again = alerts.ingest(storm("db-prod-03", "app-payroll-01", "mail-ex-01"))
    assert [a["action"] for a in again] == ["repeat"] * 3 and {a["incident"] for a in again} == {"INC0010003"}


def test_the_webhook_path_one_alert_per_call():
    """Root first, then the symptoms one by one: the first symptom server keeps its own incident
    (one server is below the threshold), from the second one on they join the root's incident."""
    steps = [alerts.ingest(storm(h))[0] for h in ("db-prod-01", "db-prod-03", "app-payroll-01", "web-portal-01")]
    assert [(a["action"], a["ci"], a["incident"]) for a in steps] == [
        ("noted", "db-prod-01", "INC0010003"),      # the root alone: ordinary rule, its open incident gets a note
        ("created", "db-prod-03", "INC0010009"),    # one symptom server: its own incident
        ("noted", "db-prod-01", "INC0010003"),      # two symptom servers: folded on the root from here on
        ("noted", "db-prod-01", "INC0010003")]
    assert [a.get("folded", 0) for a in steps] == [0, 0, 1, 1]
    assert incident_count() == 9  # nothing is merged or moved afterwards


def test_symptoms_before_the_root_keep_their_incidents():
    alerts.ingest(storm("db-prod-03", "mail-relay-02"))
    actions = alerts.ingest(storm("db-prod-01"))
    assert [(a["action"], a["incident"]) for a in actions] == [("noted", "INC0010003")] and "folded" not in actions[0]


def test_root_alert_clears_while_symptoms_fire_nothing_is_resolved():
    alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01"))
    actions = alerts.ingest([cleared("db-prod-01", "db-prod-01 is in trouble")])
    assert [(a["action"], a["incident"], a["detail"]) for a in actions] == [("cleared", "INC0010009", "")]
    inc = server.get_incident("INC0010009")
    assert inc["state"] == "New"
    assert ("Nothing is firing on db-prod-01 itself anymore, but 2 symptom alert(s) on app-payroll-01, db-prod-03 "
            "still are. I resolve nothing automatically") in inc["work_notes"]
    assert "can probably be resolved" not in inc["work_notes"]
    assert len(server.list_alerts()) == 2


def test_cleared_symptoms_give_one_note_per_batch():
    alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01") + [firing("app-payroll-01", "Job queue is growing")])
    before = server.get_incident("INC0010009")["work_notes"]
    assert before == ""
    actions = alerts.ingest([cleared("app-payroll-01", "app-payroll-01 is in trouble"),
                             cleared("app-payroll-01", "Job queue is growing"),
                             cleared("db-prod-03", "db-prod-03 is in trouble")])
    assert [(a["action"], a["ci"], a["incident"]) for a in actions] == [
        ("cleared", "app-payroll-01", "INC0010009"), ("cleared", "app-payroll-01", "INC0010009"),
        ("cleared", "db-prod-03", "INC0010009")]
    notes = server.get_incident("INC0010009")["work_notes"].splitlines()
    assert len(notes) == 1
    assert notes[0].endswith("Symptoms cleared: 3 alert(s) on 2 server(s) (app-payroll-01: app-payroll-01 is in trouble, "
                             "Job queue is growing; db-prod-03: db-prod-03 is in trouble). "
                             "1 alert(s) still firing on this incident.")
    # then the root: now the incident can probably be resolved, and it is still not resolved
    alerts.ingest([cleared("db-prod-01", "db-prod-01 is in trouble")])
    inc = server.get_incident("INC0010009")
    assert inc["state"] == "New" and inc["work_notes"].endswith("it can probably be resolved.")


def test_everything_clears_in_one_batch():
    alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01"))
    actions = alerts.ingest([cleared(h, f"{h} is in trouble") for h in ("db-prod-03", "db-prod-01", "app-payroll-01")])
    assert len(by_action(actions, "cleared")) == 3 and all(a["detail"] == "all alerts cleared" for a in actions)
    notes = server.get_incident("INC0010009")["work_notes"]
    assert notes.count("can probably be resolved") == 1 and notes.count("Symptoms cleared: 2 alert(s)") == 1
    assert server.get_incident("INC0010009")["state"] == "New" and server.list_alerts() == []


def test_a_test_server_as_root_is_never_priority_1():
    with store.connect() as conn:
        conn.execute("UPDATE incidents SET state = 'Resolved', resolution_note = 'x' WHERE ci = 'test-srv-07'")
    relate(("db-prod-03", "test-srv-07"), ("mail-relay-02", "test-srv-07"))
    actions = alerts.ingest([firing("test-srv-07", "Down", 1), firing("db-prod-03", "a", 3), firing("mail-relay-02", "b", 4)])
    assert server.get_incident(actions[0]["incident"])["priority"] == 3


def test_a_production_symptom_keeps_its_severity_under_a_test_root():
    with store.connect() as conn:
        conn.execute("UPDATE incidents SET state = 'Resolved', resolution_note = 'x' WHERE ci = 'test-srv-07'")
    relate(("db-prod-03", "test-srv-07"), ("mail-relay-02", "test-srv-07"))
    actions = alerts.ingest([firing("test-srv-07", "Down", 1), firing("db-prod-03", "a", 3), firing("mail-relay-02", "b", 2)])
    assert [(a["action"], a["ci"], a["folded"]) for a in actions] == [("created", "test-srv-07", 2)]
    assert server.get_incident(actions[0]["incident"])["priority"] == 2  # the relay is production, the root is capped at 3
    # a Disaster on a production symptom that comes later raises the incident to 1
    alerts.ingest([firing("db-prod-03", "c", 1)])
    assert server.get_incident(actions[0]["incident"])["priority"] == 1


def test_the_root_fires_again_after_clearing_and_goes_back_to_the_storm_incident():
    """Same priority as the person's ticket on the root (INC0010003, P3): the lower number must not win."""
    first = alerts.ingest(storm("db-prod-01", "app-payroll-01", "web-portal-01"))
    assert [(a["action"], a["incident"]) for a in first] == [("created", "INC0010009")]
    assert server.get_incident("INC0010009")["priority"] == 3
    alerts.ingest([cleared("db-prod-01", "db-prod-01 is in trouble")])
    again = alerts.ingest(storm("db-prod-01"))
    assert [(a["action"], a["ci"], a["incident"]) for a in again] == [("noted", "db-prod-01", "INC0010009")]
    assert "New alerts on db-prod-01" in server.get_incident("INC0010009")["work_notes"]
    # another check on the root, never seen before, goes there too, and so does the next symptom
    other = alerts.ingest([firing("db-prod-01", "Disk space below 10 %")])
    assert [(a["action"], a["incident"]) for a in other] == [("noted", "INC0010009")]
    later = alerts.ingest(storm("db-prod-03"))
    assert [(a["action"], a["incident"], a["folded"]) for a in later] == [("noted", "INC0010009", 1)]
    assert server.get_incident("INC0010003")["work_notes"] == ""
    assert {a["incident"] for a in server.list_alerts()} == {"INC0010009"}


def test_the_text_counts_the_servers_right_when_the_root_has_no_new_alert():
    alerts.ingest(storm("db-prod-01", "app-payroll-01", "web-portal-01"))
    alerts.ingest(storm("db-prod-03"))
    notes = server.get_incident("INC0010009")["work_notes"]
    assert ("Probable root cause: db-prod-01. 1 new alert on 1 server that depends on db-prod-01 in the CMDB, "
            "directly or through another server.") in notes
    assert "the 1 other" not in notes
    alerts.ingest(storm("mail-ex-01", "mail-relay-02"))
    assert "2 new alerts on 2 servers that depend on db-prod-01 in the CMDB" in server.get_incident("INC0010009")["work_notes"]
    # with a new alert on the root the sentence names the others, in the singular when there is one
    text = alerts.storm_text("db-prod-01", storm("db-prod-01"), {"db-prod-03": storm("db-prod-03")})
    assert "2 new alerts on 2 servers, and the 1 other server depends on db-prod-01 in the CMDB" in text


def test_a_symptom_server_that_becomes_a_root_gets_its_own_incident():
    relate(("test-srv-07", "mail-ex-01"))
    alerts.ingest(storm("db-prod-01", "mail-ex-01", "db-prod-03"))  # INC0010009 on db-prod-01, mail-ex-01 is a symptom
    alerts.ingest([cleared("db-prod-01", "db-prod-01 is in trouble")])
    actions = alerts.ingest(storm("mail-relay-02", "test-srv-07"))
    assert [(a["action"], a["ci"], a["incident"], a["folded"]) for a in actions] == [("created", "mail-ex-01", "INC0010010", 2)]
    inc = server.get_incident("INC0010010")
    assert inc["ci"] == "mail-ex-01" and inc["assigned_group"] == "Messaging"
    assert inc["short_description"] == ("mail-ex-01 is in trouble (probable root cause, 2 new alerts on 2 servers "
                                        "that depend on mail-ex-01)")
    assert "- none new, the earlier ones are on INC0010009" in inc["description"]
    assert "INC0010004 (Mailbox quota exceeded)" in inc["description"].splitlines()[-1]
    # nothing about mail-ex-01 as a root is written on the incident of db-prod-01, and nothing is moved
    assert "Probable root cause: mail-ex-01" not in server.get_incident("INC0010009")["work_notes"]
    assert [a["incident"] for a in server.list_alerts(ci="mail-ex-01")] == ["INC0010009"]
    # the next symptom joins the new incident, not a third one
    more = alerts.ingest([firing("mail-relay-02", "Queue is growing")])
    assert [(a["action"], a["incident"]) for a in more] == [("noted", "INC0010010")] and incident_count() == 10


def test_alerts_that_clear_on_an_incident_a_person_resolved_add_no_note():
    alerts.ingest(storm("db-prod-01", "db-prod-03", "app-payroll-01"))
    server.update_incident("INC0010009", state="Resolved", resolution_note="Database restarted.")
    before = server.get_incident("INC0010009")
    actions = alerts.ingest([cleared(h, f"{h} is in trouble") for h in ("db-prod-01", "db-prod-03", "app-payroll-01")])
    assert [(a["action"], a["incident"], a["detail"]) for a in actions] == [
        ("cleared", "INC0010009", alerts.CLOSED_ALREADY)] * 3
    after = server.get_incident("INC0010009")
    assert after["work_notes"] == before["work_notes"] and after["state"] == "Resolved"
    assert "can probably be resolved" not in after["work_notes"]
    assert server.list_alerts() == []
