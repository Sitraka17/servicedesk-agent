"""The pipeline metrics: what the sync records, what the document says, and the HTTP server."""

import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request

import pytest

from deploy.zabbix.checks import STORM
from deploy.zabbix import fire
from servicenow_mcp import server, store
from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import client, pipeline, sync
from zabbix_mcp import server as zabbix_server

NOW = 1798200000.0  # 2026-12-25 12:00:00 UTC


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


def storm(zabbix):
    name_of = {(host, key): (name, severity) for host, key, name, severity in fire.CHECKS}
    for host, key in STORM:
        zabbix.add_problem(host, *name_of[host, key])


def sync_once(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["sync", *args])
    sync.main()


def run_rows():
    conn = sqlite3.connect(store.db_path())
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id")]
    except sqlite3.OperationalError:
        return None  # no table: nothing was ever recorded
    finally:
        conn.close()


def no_nulls(value):
    if isinstance(value, dict):
        return all(no_nulls(v) for v in value.values())
    if isinstance(value, list):
        return all(no_nulls(v) for v in value)
    return value is not None


# the document on a database nobody synced yet

def test_before_any_sync_the_ages_are_minus_one_and_nothing_is_null():
    doc = pipeline.collect(NOW)
    assert doc["schema"] == 1 and doc["generated_at"] == int(NOW)
    assert doc["sync"]["runs_recorded"] == 0
    assert doc["sync"]["last_run_age_seconds"] == -1 and doc["sync"]["last_success_age_seconds"] == -1
    assert doc["sync"]["last_error"] == 0 and doc["sync"]["last_error_message"] == ""
    assert doc["pipeline"] == {"problems_tracked": 0, "incidents_tracking": 0, "fold_ratio": 0.0}
    assert no_nulls(doc)
    json.dumps(doc)


def test_open_incidents_by_priority_and_the_oldest_one():
    # Seed data: 7 open incidents (INC0010008 is resolved), the oldest opened on 2026-10-10.
    doc = pipeline.collect(NOW)
    assert doc["incidents"] == {"open": 7, "p1": 1, "p2": 1, "p3": 3, "p4": 2,
                                "oldest_open_age_seconds": NOW - 1791590400}  # 2026-10-10 00:00 UTC


def test_the_oldest_age_reads_both_date_formats_and_skips_what_it_cannot_read():
    assert pipeline._age("2026-12-25 11:00", NOW) == 3600
    assert pipeline._age("2026-12-25", NOW) == 12 * 3600
    assert pipeline._age("2027-01-01", NOW) == 0   # a clock that is ahead gives 0, not a negative age
    assert pipeline._age("yesterday", NOW) == -1 and pipeline._age(None, NOW) == -1


def test_no_open_incident_gives_minus_one_for_the_oldest_age():
    with store.connect() as conn:
        conn.execute("UPDATE incidents SET state = 'Resolved'")
    incidents = pipeline.collect(NOW)["incidents"]
    assert incidents["open"] == 0 and incidents["oldest_open_age_seconds"] == -1


def test_root_candidates_are_the_servers_at_least_two_others_depend_on():
    # db-prod-01 has five servers below it, one of them through mail-ex-01. mail-ex-01 and fw-pa-01 have one.
    with store.connect() as conn:
        assert pipeline.root_candidates(store.relations(conn)) == {"db-prod-01": 5}
    assert pipeline.root_candidates({"a": {"r"}, "b": {"r"}, "r": {"a"}}) == {"a": 2, "r": 2}  # a cycle ends


def test_roots_are_listed_before_any_storm_so_discovery_is_stable():
    assert pipeline.collect(NOW)["roots"] == [
        {"ci": "db-prod-01", "dependents": 5, "open_incidents": 1, "problems_own": 0, "problems_folded": 0}]


# what the sync records

def test_a_storm_folded_on_its_root(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch)
    doc = pipeline.collect()
    s = doc["sync"]
    assert s["runs_recorded"] == 1 and s["last_error"] == 0 and s["consecutive_failures"] == 0
    assert 0 <= s["last_success_age_seconds"] < 60 and s["last_run_age_seconds"] == s["last_success_age_seconds"]
    assert s["last_duration_seconds"] > 0
    assert (s["problems_seen"], s["problems_in"], s["incidents_created"], s["incidents_updated"]) == (12, 12, 1, 0)
    assert (s["problems_folded"], s["problems_acknowledged"], s["problems_unacknowledged"]) == (10, 12, 0)
    assert doc["pipeline"] == {"problems_tracked": 12, "incidents_tracking": 1, "fold_ratio": 12.0}
    assert doc["roots"] == [
        {"ci": "db-prod-01", "dependents": 5, "open_incidents": 2, "problems_own": 2, "problems_folded": 10}]
    assert doc["incidents"]["open"] == 8 and doc["incidents"]["p1"] == 2


def test_the_same_storm_without_folding_has_a_low_ratio(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch, "--no-fold")
    doc = pipeline.collect()
    assert doc["pipeline"] == {"problems_tracked": 12, "incidents_tracking": 5, "fold_ratio": 2.4}
    assert doc["roots"][0]["problems_own"] == 2 and doc["roots"][0]["problems_folded"] == 0


def test_a_second_run_with_nothing_to_do_keeps_what_is_tracked(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch)
    sync_once(monkeypatch)
    doc = pipeline.collect()
    assert doc["sync"]["runs_recorded"] == 2
    assert (doc["sync"]["problems_seen"], doc["sync"]["problems_in"], doc["sync"]["incidents_created"]) == (12, 0, 0)
    assert doc["pipeline"]["fold_ratio"] == 12.0  # counted from the incidents, not from the last run


def test_a_resolved_incident_no_longer_counts_as_tracking(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch)
    server.update_incident("INC0010009", state="Resolved", resolution_note="Database restarted.")
    doc = pipeline.collect()
    assert doc["pipeline"] == {"problems_tracked": 0, "incidents_tracking": 0, "fold_ratio": 0.0}
    assert doc["roots"][0]["problems_folded"] == 0 and doc["roots"][0]["open_incidents"] == 1


def test_a_dry_run_records_nothing(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch, "--dry-run")
    assert run_rows() in (None, [])


def test_the_unacknowledged_count_is_what_zabbix_still_shows_unacknowledged(zabbix, monkeypatch, capsys):
    zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5)
    zabbix.add_problem("printer-floor-3", "Out of toner", severity=2)        # not in the CMDB: never acknowledged
    zabbix.add_problem("web-portal-01", "Nginx is down", severity=4, suppressed=True)   # maintenance: left alone
    result = sync.run()
    assert result["zabbix"] == {"problems_open": 3, "about_the_pipeline": 0, "unacknowledged": 1}
    sync_once(monkeypatch)
    s = pipeline.collect()["sync"]
    assert (s["problems_seen"], s["problems_unacknowledged"], s["problems_unmatched"]) == (3, 1, 1)


def test_a_dry_run_counts_everything_it_would_take_as_unacknowledged(zabbix):
    storm(zabbix)
    assert sync.run(dry_run=True)["zabbix"] == {"problems_open": 12, "about_the_pipeline": 0, "unacknowledged": 12}


def test_problems_of_the_template_that_watches_the_pipeline_are_left_alone(zabbix, monkeypatch, capsys):
    # Without this the trigger "problems on hosts missing from the CMDB" would count its own problem forever.
    own = (("scope", "notice"), ("class", "software"), ("target", "servicedesk-agent"))
    zabbix.add_problem("servicedesk-pipeline", "Pipeline: Problems on hosts missing from the CMDB", 1, tags=own)
    zabbix.add_problem("servicedesk-pipeline", "Pipeline: Sync is failing", 4, tags=own)
    zabbix.add_problem("db-prod-03", "PostgreSQL is not answering", severity=5, tags=(("target", "postgresql"),))
    before = len(zabbix.acknowledgements)
    sync_once(monkeypatch)
    assert "2 problems about this pipeline itself (tag target: servicedesk-agent) left alone." in capsys.readouterr().out
    assert len(zabbix.acknowledgements) == before + 1
    s = pipeline.collect()["sync"]
    assert (s["problems_seen"], s["problems_in"], s["problems_unmatched"], s["problems_unacknowledged"]) == (3, 1, 0, 0)


def test_a_failed_run_sets_the_flag_and_keeps_the_counts_of_the_last_good_one(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch)
    monkeypatch.setenv("ZABBIX_TOKEN", "not-the-token")
    for _ in range(2):
        with pytest.raises(SystemExit):
            sync_once(monkeypatch)
    rows = run_rows()
    assert [r["ok"] for r in rows] == [1, 0, 0]
    with store.connect() as conn:
        conn.execute("UPDATE sync_runs SET started = ? WHERE ok = 1", (NOW - 900,))
        conn.execute("UPDATE sync_runs SET started = ? WHERE ok = 0", (NOW - 30,))
    s = pipeline.collect(NOW)["sync"]
    assert s["last_error"] == 1 and s["consecutive_failures"] == 2
    assert "Zabbix API error on problem.get" in s["last_error_message"]
    assert s["last_run_age_seconds"] == 30 and s["last_success_age_seconds"] == 900
    assert (s["problems_seen"], s["problems_in"], s["problems_folded"]) == (12, 12, 10)


def test_a_failure_before_any_success_leaves_the_success_age_at_minus_one(monkeypatch, capsys):
    monkeypatch.setenv("ZABBIX_URL", "http://127.0.0.1:9")  # nothing listens there
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    with pytest.raises(SystemExit):
        sync_once(monkeypatch)
    s = pipeline.collect()["sync"]
    assert s["last_error"] == 1 and s["last_success_age_seconds"] == -1 and s["last_run_age_seconds"] >= 0
    assert s["last_error_message"].startswith("Cannot reach Zabbix") and s["problems_seen"] == 0


def test_a_run_after_a_failure_clears_the_flag(zabbix, monkeypatch, capsys):
    monkeypatch.setenv("ZABBIX_TOKEN", "not-the-token")
    with pytest.raises(SystemExit):
        sync_once(monkeypatch)
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    sync_once(monkeypatch)
    s = pipeline.collect()["sync"]
    assert s["last_error"] == 0 and s["last_error_message"] == "" and s["consecutive_failures"] == 0


def test_failed_acknowledgements_count_as_a_failed_run_that_still_has_its_counts(zabbix, monkeypatch, capsys):
    storm(zabbix)

    def refuse(*args, **kwargs):
        raise client.ZabbixError("Zabbix API error on event.acknowledge: no permissions")

    monkeypatch.setattr(client, "acknowledge", refuse)
    with pytest.raises(SystemExit):
        sync_once(monkeypatch)
    s = pipeline.collect()["sync"]
    assert s["last_error"] == 1 and s["last_success_age_seconds"] == -1
    assert s["last_error_message"] == ("1 acknowledgements failed. "
                                       "Zabbix API error on event.acknowledge: no permissions")
    assert (s["problems_in"], s["incidents_created"], s["acknowledgements_failed"]) == (12, 1, 1)
    assert (s["problems_acknowledged"], s["problems_unacknowledged"]) == (0, 12)


def test_the_numbers_survive_a_restart(zabbix, monkeypatch, capsys):
    # Nothing is kept in memory: a second process only has the database file.
    storm(zabbix)
    sync_once(monkeypatch)
    before = pipeline.collect(NOW)
    import importlib
    importlib.reload(pipeline)
    assert pipeline.collect(NOW) == before


def test_only_the_last_runs_are_kept(monkeypatch):
    monkeypatch.setattr(pipeline, "KEEP_RUNS", 3)
    for i in range(5):
        pipeline.record_sync(NOW + i, 0.1, {"summary": {"problems_in": i}, "zabbix": {}})
    assert [json.loads(r["summary"])["problems_in"] for r in run_rows()] == [2, 3, 4]


def test_a_long_error_message_is_cut():
    pipeline.record_sync(NOW, 0.1, error="x" * 5000)
    assert len(pipeline.collect(NOW)["sync"]["last_error_message"]) == pipeline.ERROR_MAX_CHARS


def test_the_sync_survives_a_database_that_refuses_the_record(zabbix, monkeypatch, capsys):
    storm(zabbix)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(pipeline, "record_sync", broken)
    sync_once(monkeypatch)
    out = capsys.readouterr()
    assert "12 of 12 problems acknowledged" in out.out
    assert "Could not record this run for the pipeline metrics: database is locked" in out.err


# the MCP tool records its runs like the command line

def test_a_sync_through_the_mcp_tool_is_recorded(zabbix):
    storm(zabbix)
    done = zabbix_server.sync_zabbix_problems()
    assert done["summary"]["acknowledged"] == 12
    s = pipeline.collect()["sync"]
    assert s["runs_recorded"] == 1 and s["last_error"] == 0 and s["consecutive_failures"] == 0
    assert 0 <= s["last_success_age_seconds"] < 60
    assert (s["problems_seen"], s["problems_in"], s["problems_folded"], s["problems_acknowledged"]) == (12, 12, 10, 12)


def test_a_failing_sync_through_the_mcp_tool_is_recorded_as_failed(zabbix, monkeypatch):
    monkeypatch.setenv("ZABBIX_TOKEN", "not-the-token")
    for _ in range(2):
        assert "Zabbix API error on problem.get" in zabbix_server.sync_zabbix_problems()["error"]
    s = pipeline.collect()["sync"]
    assert s["runs_recorded"] == 2 and s["last_error"] == 1 and s["consecutive_failures"] == 2
    assert s["last_success_age_seconds"] == -1 and "Zabbix API error on problem.get" in s["last_error_message"]


def test_a_dry_run_through_the_mcp_tool_records_nothing(zabbix):
    storm(zabbix)
    assert zabbix_server.sync_zabbix_problems(dry_run=True)["dry_run"]
    assert run_rows() in (None, [])


def test_run_recorded_raises_the_error_again_after_writing_it_down(zabbix, monkeypatch):
    monkeypatch.setenv("ZABBIX_TOKEN", "not-the-token")
    with pytest.raises(client.ZabbixError):
        sync.run_recorded()
    assert [r["ok"] for r in run_rows()] == [0]
    with pytest.raises(client.ZabbixError):
        sync.run_recorded(dry_run=True)
    assert len(run_rows()) == 1


# reading writes nothing

def digest():
    with open(store.db_path(), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def test_reading_leaves_the_database_file_as_it_is_and_creates_no_table():
    before = digest()
    assert run_rows() is None
    doc = pipeline.collect(NOW)
    assert doc["sync"]["runs_recorded"] == 0 and doc["sync"]["consecutive_failures"] == 0
    assert run_rows() is None and digest() == before


def test_reading_after_a_sync_leaves_the_file_as_it_is(zabbix, monkeypatch, capsys):
    storm(zabbix)
    sync_once(monkeypatch)
    before = digest()
    pipeline.collect()
    assert digest() == before


def test_a_missing_database_is_an_error_and_is_not_created(tmp_path, monkeypatch):
    nowhere = tmp_path / "typo" / "snow.db"
    monkeypatch.setenv("SNOW_DB", str(nowhere))
    with pytest.raises(FileNotFoundError, match="no incident database at"):
        pipeline.collect(NOW)
    assert not nowhere.exists() and not nowhere.parent.exists()


def test_a_database_without_the_dependency_table_has_no_root_candidate():
    conn = sqlite3.connect(store.db_path())
    conn.execute("DROP TABLE cmdb_rel")
    conn.commit()
    conn.close()
    assert pipeline.collect(NOW)["roots"] == []


def test_a_path_with_characters_that_mean_something_in_a_uri(tmp_path, monkeypatch):
    odd = tmp_path / "a b#c?d%20"
    odd.mkdir()
    monkeypatch.setenv("SNOW_DB", store.reset(str(odd / "snow.db")))
    assert pipeline.collect(NOW)["incidents"]["open"] == 7
    assert os.listdir(odd) == ["snow.db"]


@pytest.mark.parametrize("summary", ["[1]", "3", '"text"', "null", ""])
def test_a_summary_that_is_not_an_object_reads_as_no_counts(summary):
    pipeline.record_sync(NOW - 10, 0.1, {"summary": {"problems_in": 4}, "zabbix": {"problems_open": 4}})
    with store.connect() as conn:
        conn.execute("UPDATE sync_runs SET summary = ?", (summary,))
    s = pipeline.collect(NOW)["sync"]
    assert s["runs_recorded"] == 1 and s["problems_in"] == 0 and s["last_error"] == 0


def test_a_count_that_is_null_in_a_row_reads_as_zero():
    pipeline.record_sync(NOW - 10, 0.1, {"summary": {"problems_in": None, "folded": None}, "zabbix": {}})
    with store.connect() as conn:
        conn.execute("UPDATE sync_runs SET problems_seen = NULL, unacknowledged = NULL")
    doc = pipeline.collect(NOW)
    assert no_nulls(doc) and doc["sync"]["problems_in"] == 0 and doc["sync"]["problems_seen"] == 0


# the HTTP server

@pytest.fixture
def endpoint():
    httpd = pipeline.make_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_get_metrics_json_returns_the_document(endpoint):
    with urllib.request.urlopen(endpoint + "/metrics.json", timeout=5) as resp:
        assert resp.status == 200 and resp.headers["Content-Type"] == "application/json"
        doc = json.loads(resp.read())
    assert set(doc) == {"schema", "generated_at", "sync", "pipeline", "incidents", "roots"}
    assert doc["incidents"]["open"] == 7


def test_a_query_string_is_accepted_and_any_other_path_is_a_404(endpoint):
    with urllib.request.urlopen(endpoint + "/metrics.json?x=1", timeout=5) as resp:
        assert resp.status == 200
    for path in ("/", "/metrics", "/metrics.json/more"):
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(endpoint + path, timeout=5)
        assert err.value.code == 404 and json.loads(err.value.read()) == {"error": "GET /metrics.json"}


def test_the_server_only_reads(endpoint):
    req = urllib.request.Request(endpoint + "/metrics.json", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(req, timeout=5)
    assert err.value.code == 501  # http.server answers that for a method the handler does not have


def test_an_unreadable_database_is_a_500_with_a_reason_not_a_hang(endpoint, monkeypatch):
    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(pipeline, "collect", broken)
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(endpoint + "/metrics.json", timeout=5)
    assert err.value.code == 500
    assert json.loads(err.value.read()) == {"error": "cannot read the incident database: file is not a database"}


def test_any_other_failure_is_a_500_with_its_type_not_a_dropped_connection(endpoint):
    # Measured before the fix: this row made the request thread raise AttributeError and the client got no answer.
    pipeline.record_sync(NOW, 0.1, {"summary": {"problems_in": 1}, "zabbix": {}})
    with store.connect() as conn:
        conn.execute("UPDATE sync_runs SET summary = ?", ('{"problems_in": "many"}',))
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(endpoint + "/metrics.json", timeout=5)
    assert err.value.code == 500
    assert json.loads(err.value.read())["error"].startswith("cannot build the document: ValueError: invalid literal")


def test_a_summary_that_is_a_list_is_answered(endpoint):
    pipeline.record_sync(NOW, 0.1, {"summary": {"problems_in": 1}, "zabbix": {}})
    with store.connect() as conn:
        conn.execute("UPDATE sync_runs SET summary = '[1]'")
    with urllib.request.urlopen(endpoint + "/metrics.json", timeout=5) as resp:
        assert resp.status == 200 and json.loads(resp.read())["sync"]["problems_in"] == 0


def test_a_missing_database_is_a_500_that_names_the_path_and_creates_nothing(endpoint, tmp_path, monkeypatch):
    nowhere = tmp_path / "not-there.db"
    monkeypatch.setenv("SNOW_DB", str(nowhere))
    with pytest.raises(urllib.error.HTTPError) as err:
        urllib.request.urlopen(endpoint + "/metrics.json", timeout=5)
    assert err.value.code == 500
    assert json.loads(err.value.read()) == {
        "error": f"cannot read the incident database: no incident database at {nowhere}"}
    assert not nowhere.exists()


def test_a_locked_database_is_given_up_before_a_zabbix_item_would_time_out(endpoint):
    locker = sqlite3.connect(store.db_path(), isolation_level=None)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        with pytest.raises(urllib.error.HTTPError) as err:
            urllib.request.urlopen(endpoint + "/metrics.json", timeout=10)
        took = time.monotonic() - started
    finally:
        locker.execute("ROLLBACK")
        locker.close()
    assert err.value.code == 500 and "database is locked" in json.loads(err.value.read())["error"]
    assert took < 3.0  # the default timeout of a Zabbix HTTP agent item


def test_without_a_database_the_command_line_stops_with_a_sentence(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "not-there.db"))
    monkeypatch.setattr("sys.argv", ["pipeline"])
    with pytest.raises(SystemExit) as stop:
        pipeline.main()
    assert str(stop.value).startswith("Cannot read the incident database: no incident database at")


def test_the_listen_address():
    assert pipeline.parse_bind("127.0.0.1:9108") == ("127.0.0.1", 9108)
    assert pipeline.parse_bind("9108") == ("127.0.0.1", 9108) and pipeline.parse_bind(":9108") == ("127.0.0.1", 9108)
    assert pipeline.parse_bind("0.0.0.0:80") == ("0.0.0.0", 80)
    for bad in ("", "localhost", "127.0.0.1:", "127.0.0.1:http", "127.0.0.1:0", "127.0.0.1:70000"):
        with pytest.raises(ValueError):
            pipeline.parse_bind(bad)


def test_serve_refuses_a_bad_address_with_a_sentence(monkeypatch):
    monkeypatch.setattr("sys.argv", ["pipeline", "--serve", "nowhere"])
    with pytest.raises(SystemExit) as stop:
        pipeline.main()
    assert str(stop.value).startswith("Cannot listen on nowhere")


def test_without_serve_the_document_is_printed(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["pipeline"])
    pipeline.main()
    assert json.loads(capsys.readouterr().out)["incidents"]["open"] == 7
