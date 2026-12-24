import pytest

from servicenow_mcp import server, store


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "snow.db"))
    store.reset()


def test_search_open_incidents_on_ci():
    numbers = [i["number"] for i in server.search_incidents(ci="app-payroll-01")]
    assert numbers == ["INC0010001", "INC0010006"]


def test_search_excludes_resolved_by_default():
    assert server.search_incidents(ci="fw-pa-01") == []
    assert len(server.search_incidents(ci="fw-pa-01", open_only=False)) == 1


def test_unknown_incident_and_ci():
    assert "error" in server.get_incident("INC0099999")
    assert "error" in server.get_ci("nope-01")


def test_production_cis_without_backup():
    names = [c["name"] for c in server.list_cis(environment="production", without_backup=True)]
    assert names == ["db-prod-03", "web-portal-01"]


def test_create_incident_defaults_to_owner_group():
    created = server.create_incident("DB down", ci="db-prod-03", priority=1)
    assert created == {"created": "INC0010009", "assigned_group": "DBA-Team"}
    assert server.get_incident("INC0010009")["state"] == "New"


def test_create_refuses_duplicate_on_ci_with_open_incident():
    refused = server.create_incident("VPN to Bank X drops", ci="vpn-gw-02", priority=2)
    assert "INC0010002" in refused["error"]
    allowed = server.create_incident("New VPN for supplier Y", ci="vpn-gw-02", priority=3, different_problem=True)
    assert allowed["created"] == "INC0010009"


def test_create_rejects_unknown_ci_and_bad_priority():
    assert "error" in server.create_incident("x", ci="ghost", priority=2)
    assert "error" in server.create_incident("x", ci="db-prod-03", priority=7)


def test_resolve_requires_a_note():
    assert "error" in server.update_incident("INC0010006", state="Resolved")
    server.update_incident("INC0010006", state="Resolved", resolution_note="Service restarted")
    assert server.get_incident("INC0010006")["state"] == "Resolved"


def test_work_notes_are_appended():
    server.update_incident("INC0010001", work_note="first")
    server.update_incident("INC0010001", work_note="second")
    notes = server.get_incident("INC0010001")["work_notes"]
    assert "first" in notes and "second" in notes


def test_filters_are_case_insensitive_and_callers_validated():
    assert len(server.list_cis(environment="Production", without_backup=True)) == 2
    assert server.get_ci("DB-PROD-03")["owner_group"] == "DBA-Team"
    assert "error" in server.search_incidents(caller="service_desk")[0]


async def test_ten_tools_and_only_two_of_them_write():
    names = {t.name for t in await server.mcp.list_tools()}
    assert len(names) == 10 and "get_ci_dependencies" in names
    assert server.WRITE_TOOLS == {"create_incident", "update_incident"}


def test_dependencies_of_a_ci_both_ways():
    assert server.get_ci_dependencies("DB-PROD-01") == {
        "ci": "db-prod-01", "depends_on": [], "depends_on_indirectly": [],
        "used_by": ["app-payroll-01", "db-prod-03", "mail-ex-01", "web-portal-01"],
        "used_by_indirectly": ["mail-relay-02"],
    }
    relay = server.get_ci_dependencies("mail-relay-02")
    assert relay["depends_on"] == ["mail-ex-01"] and relay["depends_on_indirectly"] == ["db-prod-01"]
    assert relay["used_by"] == []
    assert "error" in server.get_ci_dependencies("nope-01")


def test_one_ci_has_no_relation_and_every_relation_is_between_known_cis():
    alone = server.get_ci_dependencies("test-srv-07")
    assert not any(alone[k] for k in ("depends_on", "depends_on_indirectly", "used_by", "used_by_indirectly"))
    known = {ci[0] for ci in store.CIS}
    assert all(child in known and parent in known and child != parent for child, parent in store.RELATIONS)


def test_reading_dependencies_ends_on_a_cycle():
    with store.connect() as conn:
        conn.execute("INSERT INTO cmdb_rel VALUES ('db-prod-01', 'mail-relay-02')")
    looped = server.get_ci_dependencies("mail-ex-01")
    assert looped["depends_on"] == ["db-prod-01"] and looped["depends_on_indirectly"] == ["mail-relay-02"]
    assert "mail-ex-01" not in looped["depends_on_indirectly"] + looped["used_by_indirectly"]


def test_a_database_made_before_the_relations_still_opens():
    with store.connect() as conn:
        conn.execute("DROP TABLE cmdb_rel")
    assert server.get_ci_dependencies("db-prod-03")["depends_on"] == []
