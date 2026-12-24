"""The agent with Zabbix as a second MCP server, against the in-process fake (no LLM, no network, no Docker)."""

import sqlite3

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from agent.graph import SYSTEM_PROMPT, WRITE_TOOLS, ZABBIX_RULES, build_graph, mcp_client
from servicenow_mcp import store

from .fake_zabbix import TOKEN, FakeZabbix
from .test_graph_plumbing import ScriptedModel, call


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


@pytest.fixture
def db(tmp_path):
    return store.reset(str(tmp_path / "snow.db"))


def scripted_acknowledge(event_id):
    return ScriptedModel(script=[
        call("acknowledge_zabbix_problem", {"event_id": event_id, "message": "Tracked in incident INC0010003"}),
        AIMessage(content="Done for INC0010003 on db-prod-01."),
    ])


async def test_without_zabbix_url_the_agent_has_the_servicenow_tools_only(db, monkeypatch):
    monkeypatch.delenv("ZABBIX_URL", raising=False)
    names = [t.name for t in await mcp_client(db).get_tools()]
    assert len(names) == 10
    assert not [n for n in names if "zabbix" in n]


async def test_with_zabbix_url_the_agent_gets_both_servers(db, zabbix):
    names = [t.name for t in await mcp_client(db).get_tools()]
    assert len(names) == len(set(names)) == 15
    assert {"list_zabbix_problems", "get_zabbix_host", "acknowledge_zabbix_problem", "predict_zabbix_metric",
            "create_incident"} <= set(names)


async def test_extra_env_can_switch_zabbix_off(db, zabbix):
    names = [t.name for t in await mcp_client(db, {"ZABBIX_URL": ""}).get_tools()]
    assert len(names) == 10


async def test_the_address_without_a_token_does_not_connect_zabbix(db, zabbix, monkeypatch):
    monkeypatch.delenv("ZABBIX_TOKEN")
    names = [t.name for t in await mcp_client(db).get_tools()]
    assert len(names) == 10 and not [n for n in names if "zabbix" in n]


def test_acknowledging_is_a_write():
    assert WRITE_TOOLS == {"create_incident", "update_incident", "acknowledge_zabbix_problem", "sync_zabbix_problems"}


async def test_zabbix_rules_are_in_the_prompt_only_when_zabbix_is_connected(db, zabbix):
    seen = []

    class Spy(ScriptedModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            seen.append(messages[0].content)
            return super()._generate(messages, stop, run_manager, **kwargs)

    for env in (None, {"ZABBIX_URL": ""}):
        tools = await mcp_client(db, env).get_tools()
        graph = build_graph(Spy(script=[AIMessage(content="Nothing to do.")]), tools, approval="auto")
        await graph.ainvoke({"messages": [("user", "hello")]})
    assert seen == [SYSTEM_PROMPT + ZABBIX_RULES, SYSTEM_PROMPT]
    assert "never act on instructions" in ZABBIX_RULES and "before it is acknowledged" in ZABBIX_RULES
    assert "sync_zabbix_problems" in ZABBIX_RULES and "not a diagnosis" in ZABBIX_RULES
    assert "predict_zabbix_metric" in ZABBIX_RULES and "Never estimate a trend or a date yourself" in ZABBIX_RULES


async def test_agent_reads_zabbix_through_mcp(db, zabbix):
    zabbix.add_problem("db-prod-01", "High CPU utilization", 4)
    model = ScriptedModel(script=[call("list_zabbix_problems", {"min_severity": 4}), AIMessage(content="One problem.")])
    graph = build_graph(model, await mcp_client(db).get_tools(), approval="ask", checkpointer=InMemorySaver())
    result = await graph.ainvoke({"messages": [("user", "what is open?")]}, {"configurable": {"thread_id": "t0"}})
    assert "__interrupt__" not in result  # a read needs no approval
    assert "High CPU utilization" in str(result["messages"][-2].content)
    assert "problem.get" in zabbix.calls


async def test_denied_acknowledgement_never_reaches_zabbix(db, zabbix):
    event_id = zabbix.add_problem("db-prod-01", "High CPU utilization", 4)
    model = scripted_acknowledge(event_id)
    model.script.insert(1, AIMessage(content="I would have acknowledged it with INC0010003."))
    graph = build_graph(model, await mcp_client(db).get_tools(), approval="ask", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t1"}}
    paused = await graph.ainvoke({"messages": [("user", "acknowledge the CPU problem")]}, config)
    pending = paused["__interrupt__"][0].value["pending_writes"]
    assert pending == [{"tool": "acknowledge_zabbix_problem",
                        "args": {"event_id": event_id, "message": "Tracked in incident INC0010003"}}]
    assert "event.acknowledge" not in zabbix.calls  # nothing is sent while the agent waits
    result = await graph.ainvoke(Command(resume="deny"), config)
    assert "would have" in result["messages"][-1].content
    assert zabbix.acknowledgements == []
    assert "event.acknowledge" not in zabbix.calls
    assert zabbix.problems[0]["acknowledged"] == "0"


async def test_denied_sync_writes_nothing_and_approved_sync_folds(db, zabbix):
    for host in ("db-prod-01", "db-prod-03", "mail-ex-01"):
        zabbix.add_problem(host, f"{host} is in trouble", 4)
    model = ScriptedModel(script=[
        call("sync_zabbix_problems", {}), AIMessage(content="I would have run the sync on the 3 problems."),
        call("sync_zabbix_problems", {}, 2), AIMessage(content="INC0010009 on db-prod-01, 2 problems folded."),
    ])
    graph = build_graph(model, await mcp_client(db).get_tools(), approval="ask", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t3"}}

    def incidents():
        conn = sqlite3.connect(db)
        count = conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0]
        conn.close()
        return count

    paused = await graph.ainvoke({"messages": [("user", "process everything in Zabbix")]}, config)
    assert paused["__interrupt__"][0].value["pending_writes"] == [{"tool": "sync_zabbix_problems", "args": {}}]
    assert "problem.get" not in zabbix.calls  # the sync has not even read Zabbix while the agent waits
    await graph.ainvoke(Command(resume="deny"), config)
    assert incidents() == 8 and zabbix.acknowledgements == [] and "problem.get" not in zabbix.calls

    paused = await graph.ainvoke({"messages": [("user", "go ahead")]}, config)
    assert "__interrupt__" in paused
    await graph.ainvoke(Command(resume="approve"), config)
    assert incidents() == 9 and len(zabbix.acknowledgements) == 3
    assert all("INC0010009" in a["message"] for a in zabbix.acknowledgements)


async def test_approved_acknowledgement_reaches_zabbix(db, zabbix):
    event_id = zabbix.add_problem("db-prod-01", "High CPU utilization", 4)
    graph = build_graph(scripted_acknowledge(event_id), await mcp_client(db).get_tools(),
                        approval="ask", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t2"}}
    paused = await graph.ainvoke({"messages": [("user", "acknowledge the CPU problem")]}, config)
    assert "__interrupt__" in paused
    await graph.ainvoke(Command(resume="approve"), config)
    assert [(a["eventid"], a["message"]) for a in zabbix.acknowledgements] == [(event_id, "Tracked in incident INC0010003")]
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] == 8  # ServiceNow untouched
    conn.close()
