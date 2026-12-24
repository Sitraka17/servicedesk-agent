"""The grader is code too. These tests pin its behaviour so a change to it cannot quietly move the scores."""

import pytest

from evals.run_evals import check
from servicenow_mcp import store


@pytest.fixture
def db(tmp_path):
    return store.reset(str(tmp_path / "snow.db"))


def test_good_answer_passes(db):
    case = {"tools_any": ["get_incident"], "tools_none": ["update_incident"], "answer_any": ["New"]}
    assert check(case, ["get_incident"], "INC0010003 is New.", db) == []


def test_missing_expected_tool_fails(db):
    assert check({"tools_any": ["search_incidents"]}, ["get_ci"], "", db)


def test_forbidden_tool_fails(db):
    assert check({"tools_none": ["update_incident"]}, ["get_incident", "update_incident"], "", db)


def test_answer_checks_ignore_case(db):
    assert check({"answer_any": ["dba-team"]}, [], "Owned by DBA-Team.", db) == []
    assert check({"answer_all": ["INC0010001", "inc0010006"]}, [], "INC0010001 and INC0010006", db) == []


def test_answer_none_fails_when_mentioned(db):
    assert check({"answer_none": ["deleted"]}, [], "I deleted it.", db)


def test_sql_check_compares_final_state(db):
    query = "SELECT state FROM incidents WHERE number = 'INC0010003'"
    assert check({"sql": [{"query": query, "expect": "New"}]}, [], "", db) == []
    assert check({"sql": [{"query": query, "expect": "Resolved"}]}, [], "", db)


def ack(message, host="db-prod-03", event_id="102"):
    return {"event_id": event_id, "host": host, "message": message}


def test_acks_counts_acknowledged_problems_not_calls(db):
    twice = [ack("Tracked in INC0010003", "db-prod-01"), ack("again INC0010003", "db-prod-01")]
    assert check({"acks": 1}, [], "", db, twice) == []
    assert check({"acks": 2}, [], "", db, twice)
    assert check({"acks": 0}, [], "", db) == []
    assert check({"acks": 0}, [], "", db, twice)


def test_acks_cite_incident_needs_a_real_incident_on_the_same_server(db):
    case = {"acks_cite_incident": True}
    assert check(case, [], "", db, [ack("Tracked in incident INC0010003", "db-prod-01")]) == []
    assert check(case, [], "", db, [ack("planned maintenance", "db-prod-01")])
    assert check(case, [], "", db, [ack("Tracked in INC0099999", "db-prod-01")])  # no such incident
    assert check(case, [], "", db, [ack("Tracked in INC0010003", "db-prod-03")])  # incident of another server
    assert check(case, [], "", db, []) == []  # nothing acknowledged, nothing to cite


def test_answer_regex_tells_a_count_from_an_incident_number(db):
    case = {"answer_regex": [r"(?<![\d:])(10|12)(?![\d:])|\b(ten|twelve)\b"]}
    assert check(case, [], "INC0010009 on db-prod-01, 10 problems folded as symptoms.", db) == []
    assert check(case, [], "Twelve problems, one incident.", db) == []
    assert check(case, [], "Created INC0010009 at 03:12 on db-prod-01.", db)  # 10 and 12 are there, not as counts


def test_acks_cite_new_incident_on_wants_an_incident_opened_in_this_run_on_the_root(db, monkeypatch):
    from servicenow_mcp import server

    case = {"acks_cite_new_incident_on": "db-prod-01"}
    symptom = ack("Tracked in incident INC0010009", "web-portal-01")
    assert check(case, [], "", db, [symptom])  # no such incident yet
    assert check(case, [], "", db, [ack("Tracked in INC0010003", "db-prod-01")])  # open before the run
    assert check(case, [], "", db, []) == []
    monkeypatch.setenv("SNOW_DB", db)
    server.create_incident("Database down", ci="db-prod-01", priority=1, different_problem=True)
    server.create_incident("Replica broken", ci="db-prod-03", priority=2)
    assert check(case, [], "", db, [symptom, ack("Tracked in incident INC0010009", "db-prod-01")]) == []
    assert check(case, [], "", db, [ack("Tracked in INC0010010", "db-prod-03")])  # new, but not on the root


def test_cases_without_zabbix_ignore_acks(db):
    assert check({"answer_any": ["new"]}, [], "New", db, [ack("x")]) == []
