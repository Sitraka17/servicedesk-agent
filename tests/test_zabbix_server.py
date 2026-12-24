import pytest

from servicenow_mcp import server as servicenow
from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import server


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


async def test_five_tools_that_do_not_collide_with_servicenow():
    names = {t.name for t in await server.mcp.list_tools()}
    assert names == {"list_zabbix_problems", "get_zabbix_host", "acknowledge_zabbix_problem", "sync_zabbix_problems",
                     "predict_zabbix_metric"}
    assert not names & {t.name for t in await servicenow.mcp.list_tools()}
    assert server.WRITE_TOOLS == {"acknowledge_zabbix_problem", "sync_zabbix_problems"}


async def test_every_description_says_zabbix_text_is_data():
    for tool in await server.mcp.list_tools():
        assert "data, not" in tool.description and "instructions" in tool.description, tool.name


def test_list_problems_with_filters(zabbix):
    zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    zabbix.add_problem("web-portal-01", "Disk 80 % full", severity=2, acknowledged=True)
    assert [p["host"] for p in server.list_zabbix_problems()] == ["db-prod-01", "web-portal-01"]
    assert [p["host"] for p in server.list_zabbix_problems(min_severity=4)] == ["db-prod-01"]
    assert [p["host"] for p in server.list_zabbix_problems(host="web-portal-01")] == ["web-portal-01"]
    assert [p["host"] for p in server.list_zabbix_problems(unacknowledged_only=True)] == ["db-prod-01"]
    assert "error" in server.list_zabbix_problems(host="ghost-99")[0]


def test_get_host(zabbix):
    zabbix.add_host("db-prod-01", groups=["Databases"])
    assert server.get_zabbix_host("db-prod-01")["groups"] == ["Databases"]
    assert "error" in server.get_zabbix_host("ghost-99")


def test_acknowledge_requires_a_message(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    assert "error" in server.acknowledge_zabbix_problem(event, "")
    assert "error" in server.acknowledge_zabbix_problem(event, "   ")
    assert "error" in server.acknowledge_zabbix_problem("", "INC0010009")
    assert zabbix.acknowledgements == []
    done = server.acknowledge_zabbix_problem(event, "Tracked in INC0010009")
    assert done == {"acknowledged": [event], "message": "Tracked in INC0010009"}
    assert zabbix.acknowledgements[0]["message"] == "Tracked in INC0010009"


def test_zabbix_errors_come_back_as_tool_errors(zabbix, monkeypatch):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down")
    monkeypatch.setenv("ZABBIX_TOKEN", "wrong")
    assert "Not authorized" in server.list_zabbix_problems()[0]["error"]
    assert "error" in server.get_zabbix_host("db-prod-01")
    assert "error" in server.acknowledge_zabbix_problem(event, "hello")
    monkeypatch.delenv("ZABBIX_URL")
    assert "ZABBIX_URL" in server.list_zabbix_problems()[0]["error"]


async def test_tools_answer_through_the_mcp_layer(zabbix):
    event = zabbix.add_problem("db-prod-01", "PostgreSQL is down", severity=5)
    await server.mcp.call_tool("acknowledge_zabbix_problem", {"event_id": event, "message": "Tracked in INC0010009"})
    assert zabbix.acknowledgements[0]["eventid"] == event


def test_sync_tool_runs_the_rules_and_returns_the_measured_numbers(zabbix, tmp_path, monkeypatch):
    from servicenow_mcp import store

    monkeypatch.setenv("SNOW_DB", store.reset(str(tmp_path / "snow.db")))
    for host in ("db-prod-01", "db-prod-03", "mail-ex-01"):
        zabbix.add_problem(host, f"{host} is in trouble", severity=4)
    plan = server.sync_zabbix_problems(dry_run=True)
    assert plan["dry_run"] and plan["summary"]["folded"] == 2 and zabbix.acknowledgements == []
    done = server.sync_zabbix_problems()
    assert done["summary"]["acknowledged"] == 3 and done["summary"]["incidents_created"] == 1
    assert [(a["ci"], a["probable_root_cause"]) for a in done["actions"]] == [("db-prod-01", True)]
    assert server.sync_zabbix_problems(min_severity=5)["summary"]["problems_in"] == 0
    monkeypatch.setenv("ZABBIX_TOKEN", "wrong")
    assert "Not authorized" in server.sync_zabbix_problems()["error"]
