"""From the history of a Zabbix item to plain numbers, and with --open to a low-priority incident. Fake Zabbix only."""

import sqlite3
import time

import pytest

from predict import forecasters, series, zabbix as predictions
from predict.predict import time_to_threshold
from servicenow_mcp import alerts, server as snow, store
from tests.fake_zabbix import TOKEN, FakeZabbix
from zabbix_mcp import client, server

KEY = "vfs.fs.pused[/var/lib/postgresql]"
DISK = series.disk_used()          # reaches 95 % at index 1466


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "snow.db"))
    monkeypatch.delenv("PREDICT_FORECASTER", raising=False)
    store.reset()


@pytest.fixture
def zabbix(monkeypatch):
    fake = FakeZabbix()
    monkeypatch.setenv("ZABBIX_URL", fake.start())
    monkeypatch.setenv("ZABBIX_TOKEN", TOKEN)
    yield fake
    fake.stop()


def disk_item(fake, host="db-prod-03", points=1300, key=KEY):
    item = fake.add_item(host, key, "Disk used on the data volume", units="%")
    fake.add_history(item, list(zip(DISK.timestamps()[:points], DISK.values[:points])))
    return item


def analyse(host="db-prod-03", points=1300, **kwargs):
    options = {"threshold": 95.0, "days": 28, "season_hours": 168, "horizon_hours": 336, "now": DISK.time_of(points - 1)}
    return predictions.analyse(host, KEY, **{**options, **kwargs})


def rows(query, *args):
    conn = sqlite3.connect(store.db_path())
    conn.row_factory = sqlite3.Row
    out = [dict(r) for r in conn.execute(query, args)]
    conn.close()
    return out


# the client

def test_history_sends_the_value_type_and_casts_the_strings(zabbix):
    item_id = disk_item(zabbix, points=30)
    item = client.get_item("db-prod-03", KEY)
    assert item == {"item_id": item_id, "name": "Disk used on the data volume", "key": KEY, "value_type": "0",
                    "units": "%", "numeric": True}
    got = client.history(item, DISK.time_of(10), DISK.time_of(12))
    assert got == [(DISK.time_of(i), pytest.approx(DISK.values[i], abs=1e-4)) for i in (10, 11, 12)]
    assert zabbix.calls[-2:] == ["item.get", "history.get"]


def test_a_float_item_asked_without_its_type_returns_nothing(zabbix):
    """The trap of history.get: its default table is the unsigned one. The client must never rely on it."""
    item_id = disk_item(zabbix, points=30)
    assert client.call("history.get", {"itemids": [item_id], "output": "extend"}) == []
    row = client.call("history.get", {"itemids": [item_id], "output": "extend", "history": 0, "limit": 1})[0]
    assert set(row) == {"itemid", "clock", "value", "ns"} and all(isinstance(v, str) for v in row.values())


def test_history_keeps_the_newest_rows_and_reads_unsigned_items(zabbix):
    disk_item(zabbix, points=30)
    newest = client.history(client.get_item("db-prod-03", KEY), 0, limit=5)
    assert [clock for clock, _ in newest] == DISK.timestamps()[25:30]
    counter = zabbix.add_item("mail-ex-01", "mail.queue.size", value_type="3")
    zabbix.add_history(counter, [(1000, 12), (2000, 15)])
    assert client.history(client.get_item("mail-ex-01", "mail.queue.size"), 0) == [(1000, 12.0), (2000, 15.0)]


def test_the_fake_answers_like_the_real_server_did(zabbix):
    """Each line here is something Zabbix 8.0.1 answered that my first fake did not."""
    item_id = zabbix.add_item("db-prod-03", "demo.metric")
    zabbix.add_history(item_id, [(1000, 64.4), (2000, 90.45), (3000, 20.0)])
    rows = client.call("history.get", {"itemids": [item_id], "history": 0, "sortfield": "clock"})
    assert [(r["value"], r["ns"]) for r in rows] == [("64.4", "0"), ("90.45", "1"), ("20", "2")]   # short floats, ns counts up
    with pytest.raises(client.ZabbixError, match='value must be one of "itemid", "clock", "ns"'):
        client.call("history.get", {"itemids": [item_id], "history": 0, "sortfield": "value"})
    with pytest.raises(client.ZabbixError, match='Sorting by field "value_type" not allowed'):
        client.call("item.get", {"sortfield": "value_type"})
    assert client.call("history.get", {"itemids": [item_id], "history": 0, "time_from": 2000, "time_till": 2000})[0]["clock"] == "2000"


def test_an_item_without_values_says_so_in_one_line(zabbix):
    zabbix.add_item("db-prod-03", KEY, "Disk used on the data volume", units="%")
    text = predictions.render(predictions.analyse("db-prod-03", KEY, threshold=95.0))
    assert text == (f"db-prod-03 {KEY} (Disk used on the data volume): Zabbix has no value for this item in the "
                    "period asked. No detection, no prediction.")


def test_unknown_item_text_item_and_unknown_host(zabbix):
    zabbix.add_item("db-prod-03", "system.uname", value_type="4")
    assert client.get_item("db-prod-03", "no.such.key") is None
    with pytest.raises(client.ZabbixError, match="does not hold numbers"):
        client.history(client.get_item("db-prod-03", "system.uname"), 0)
    with pytest.raises(client.ZabbixError, match="not found in Zabbix"):
        client.get_item("ghost-99", KEY)
    with pytest.raises(client.ZabbixError, match="no item with the key"):
        predictions.analyse("db-prod-03", "no.such.key")


def test_numeric_items_lists_what_a_forecast_can_read(zabbix):
    disk_item(zabbix, points=3)
    zabbix.add_item("db-prod-03", "system.uname", value_type="4")
    zabbix.add_item("db-prod-03", "net.if.in[eth0]", "Bits received", value_type="3", units="bps")
    zabbix.add_item("mail-ex-01", "mail.queue.size", value_type="3")
    assert [i["key"] for i in client.numeric_items("db-prod-03")] == ["net.if.in[eth0]", KEY]


# the analysis

def test_analyse_gives_plain_numbers(zabbix):
    disk_item(zabbix)
    result = analyse()
    assert (result["host"], result["key"], result["unit"]) == ("db-prod-03", KEY, "%")
    assert (result["points"], result["step_seconds"], result["steps_filled"]) == (673, 3600, 0)
    assert result["to"] == "2026-12-05 03:00" and result["last_value"] == DISK.values[1299]
    p = result["prediction"]
    truth = 1466 - 1299                                  # hours until the series really reaches 95 %
    assert p["within_horizon"] and p["forecaster"] == "seasonal_trend" and p["threshold"] == 95.0
    assert abs(p["median_hours"] - truth) < 12 and p["earliest_hours"] <= p["median_hours"] <= p["latest_hours"]
    assert "is predicted to reach 95 % in about" in p["text"] and "forecaster seasonal_trend" in p["text"]
    assert result["anomalies"] == [] and result["detector"] == "seasonal_mad"
    assert "no anomaly in the recent points" in predictions.render(analyse(days=42))


def test_another_forecaster_by_name_or_by_environment(zabbix, monkeypatch):
    disk_item(zabbix)
    assert analyse(forecaster="linear")["prediction"]["forecaster"] == "linear"
    monkeypatch.setenv("PREDICT_FORECASTER", "last")
    flat = analyse()["prediction"]
    assert flat["forecaster"] == "last" and flat["within_horizon"] is False and flat["median_hours"] is None
    assert "not predicted to reach 95 % within the horizon of 336 h" in flat["text"]
    with pytest.raises(ValueError, match="Unknown forecaster"):
        analyse(forecaster="crystal-ball")


def test_a_recent_spike_is_reported_with_how_far_outside(zabbix):
    item = disk_item(zabbix)
    zabbix.history[item][1290] = (DISK.time_of(1290), 0, DISK.values[1290] + 3.0)
    result = analyse(threshold=None, days=42)
    assert result["prediction"] is None and result["notes"] == []
    assert [a["time"] for a in result["anomalies"]] == ["2026-12-04 18:00"]
    found = result["anomalies"][0]
    assert found["value"] == pytest.approx(DISK.values[1290] + 3.0) and 2.0 < found["excess"] < 3.0
    assert "anomaly 2026-12-04 18:00" in predictions.render(result) and "above it" in predictions.render(result)


def test_four_weeks_are_too_short_to_judge_a_weekly_pattern_and_the_output_says_so(zabbix):
    item = disk_item(zabbix)
    zabbix.history[item][1290] = (DISK.time_of(1290), 0, DISK.values[1290] + 3.0)
    result = analyse()
    assert result["anomalies"] == [] and "cannot judge the recent points yet" in result["notes"][0]
    assert "no anomaly" not in predictions.render(result)      # it must not claim that all is fine
    assert result["prediction"]["within_horizon"]              # the prediction needs two seasons only


def test_too_little_history_says_so_and_predicts_nothing(zabbix):
    disk_item(zabbix)
    result = analyse(days=7)
    assert result["prediction"] is None and result["anomalies"] == []
    assert "less than two seasons" in result["notes"][0]
    empty = analyse(now=DISK.start - 86400)
    assert empty["points"] == 0 and empty["last_value"] is None and empty["prediction"] is None


def test_holes_in_the_history_are_counted(zabbix):
    item = disk_item(zabbix)
    del zabbix.history[item][1200:1205]
    assert analyse()["steps_filled"] == 5


# --open

def test_open_creates_one_low_priority_incident_worded_as_a_prediction(zabbix):
    disk_item(zabbix)
    actions = predictions.open_predictions([analyse()])
    assert [(a["action"], a["ci"], a["incident"]) for a in actions] == [("created", "db-prod-03", "INC0010009")]
    incident = rows("SELECT * FROM incidents WHERE number = 'INC0010009'")[0]
    assert incident["priority"] == 4 and incident["caller"] == "monitoring" and incident["assigned_group"] == "DBA-Team"
    text = incident["short_description"]
    assert text.startswith("Prediction, not a problem in Zabbix yet.") and "between" in text
    assert "0.1 to 0.9 quantiles, forecaster seasonal_trend" in text and "673 points up to 2026-12-05 03:00 UTC" in text
    alert = rows("SELECT * FROM alerts")[0]
    assert (alert["source"], alert["status"], alert["incident"]) == ("prediction", "firing", "INC0010009")
    assert zabbix.acknowledgements == []                 # there is no Zabbix problem to acknowledge


def test_a_second_run_does_not_duplicate(zabbix):
    disk_item(zabbix)
    predictions.open_predictions([analyse()])
    before = rows("SELECT number, work_notes FROM incidents")
    again = predictions.open_predictions([analyse()])
    assert [a["action"] for a in again] == ["repeat"]
    assert rows("SELECT number, work_notes FROM incidents") == before
    assert rows("SELECT occurrences FROM alerts")[0]["occurrences"] == 2


def test_an_open_incident_on_the_server_gets_a_note_and_keeps_its_priority(zabbix):
    disk_item(zabbix, host="db-prod-01")               # INC0010003 is open on it, priority 3
    actions = predictions.open_predictions([analyse("db-prod-01")])
    assert [(a["action"], a["incident"]) for a in actions] == [("noted", "INC0010003")]
    incident = rows("SELECT * FROM incidents WHERE number = 'INC0010003'")[0]
    assert incident["priority"] == 3 and "[prediction] Predicted: Disk used on the data volume reaches 95 %" in incident["work_notes"]
    assert len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS)


def test_priority_is_3_when_the_earliest_time_is_under_a_day_and_never_higher(zabbix):
    disk_item(zabbix, points=1450)                      # 16 hours before the series reaches 95 %
    result = analyse(points=1450)
    assert result["prediction"]["earliest_hours"] < 24
    predictions.open_predictions([result])
    assert rows("SELECT priority FROM incidents WHERE number = 'INC0010009'")[0]["priority"] == 3
    assert predictions.to_alert(result).severity == 3 and predictions.to_alert(analyse()).severity == 4


def test_nothing_is_opened_without_a_predicted_crossing_or_when_already_past(zabbix):
    disk_item(zabbix)
    assert predictions.open_predictions([analyse(forecaster="last")]) == []
    assert predictions.open_predictions([analyse(threshold=None)]) == []
    past = analyse(threshold=80.0)
    assert past["prediction"]["median_hours"] == 0 and predictions.open_predictions([past]) == []
    assert len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS) and rows("SELECT * FROM alerts") == []


def test_a_prediction_that_no_longer_holds_adds_a_note_and_closes_nothing(zabbix):
    disk_item(zabbix)
    predictions.open_predictions([analyse()])
    actions = predictions.open_predictions([analyse(forecaster="last")])
    assert [(a["action"], a["incident"]) for a in actions] == [("cleared", "INC0010009")]
    incident = rows("SELECT state, work_notes FROM incidents WHERE number = 'INC0010009'")[0]
    assert incident["state"] == "New" and "Alert cleared: Predicted: Disk used" in incident["work_notes"]


def test_a_host_missing_from_the_cmdb_opens_nothing(zabbix):
    disk_item(zabbix, host="nas-archive-09")
    actions = predictions.open_predictions([analyse("nas-archive-09")])
    assert [a["action"] for a in actions] == ["unmatched"] and len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS)


def test_a_prediction_never_counts_as_an_alert_for_the_folding_rule(zabbix):
    """db-prod-01 only has a prediction. Two servers that depend on it alert: nothing folds on it."""
    disk_item(zabbix, host="db-prod-01")
    predictions.open_predictions([analyse("db-prod-01")])
    actions = alerts.ingest(alerts.parse_zabbix([
        {"trigger_id": "1", "host": "db-prod-03", "trigger": "Replication is broken", "severity": "High", "event_value": "1"},
        {"trigger_id": "2", "host": "mail-relay-02", "trigger": "Queue above 500", "severity": "Average", "event_value": "1"},
        {"trigger_id": "3", "host": "web-portal-01", "trigger": "HTTP 5xx", "severity": "High", "event_value": "1"},
    ]))
    assert not [a for a in actions if a.get("probable_root_cause")]
    assert sorted(a["ci"] for a in actions) == ["db-prod-03", "mail-relay-02", "web-portal-01"]


DISASTER = {"trigger_id": "77", "host": "db-prod-03", "trigger": "Database server is unreachable",
            "severity": "Disaster", "event_value": "1", "time": "2026-12-05 04:00"}


def test_a_real_alert_never_lands_on_the_incident_a_prediction_opened(zabbix):
    """A disaster hidden as a note in a priority 4 forecast: that was the bug."""
    disk_item(zabbix)
    predictions.open_predictions([analyse()])                       # INC0010009, priority 4
    action, = alerts.ingest(alerts.parse_zabbix(DISASTER))
    assert (action["action"], action["incident"]) == ("created", "INC0010010")
    real = rows("SELECT * FROM incidents WHERE number = 'INC0010010'")[0]
    assert real["priority"] == 1 and real["short_description"] == "Database server is unreachable"
    assert "opened by a prediction and left as it is: INC0010009" in real["description"]
    forecast = rows("SELECT * FROM incidents WHERE number = 'INC0010009'")[0]
    assert forecast["priority"] == 4 and forecast["work_notes"] == ""
    # The next alert of the server joins the real incident, also when the priorities would tie.
    warning = {**DISASTER, "trigger_id": "78", "trigger": "No backup for 48 hours", "severity": "Warning"}
    assert alerts.ingest(alerts.parse_zabbix(warning))[0]["incident"] == "INC0010010"
    # And the prediction still only moves its own counter.
    assert [(a["action"], a["incident"]) for a in predictions.open_predictions([analyse()])] == [("repeat", "INC0010009")]


def test_a_real_alert_still_joins_a_persons_ticket_that_a_prediction_noted(zabbix):
    disk_item(zabbix, host="db-prod-01")
    predictions.open_predictions([analyse("db-prod-01")])           # a note on INC0010003
    action, = alerts.ingest(alerts.parse_zabbix({**DISASTER, "host": "db-prod-01"}))
    assert (action["action"], action["incident"]) == ("noted", "INC0010003")


def test_a_storm_does_not_fold_on_the_incident_of_a_prediction(zabbix):
    disk_item(zabbix, host="db-prod-01")
    for open_one in rows("SELECT number FROM incidents WHERE ci = 'db-prod-01' AND state != 'Resolved'"):
        snow.update_incident(open_one["number"], state="Resolved", resolution_note="Fixed.")
    created = predictions.open_predictions([analyse("db-prod-01")])[0]["incident"]   # the root only has a forecast
    actions = alerts.ingest(alerts.parse_zabbix([
        {"trigger_id": "1", "host": "db-prod-01", "trigger": "Database server is unreachable", "severity": "Disaster", "event_value": "1"},
        {"trigger_id": "2", "host": "mail-ex-01", "trigger": "Mail journal database is unreachable", "severity": "High", "event_value": "1"},
        {"trigger_id": "3", "host": "web-portal-01", "trigger": "HTTP 5xx", "severity": "High", "event_value": "1"},
        {"trigger_id": "4", "host": "app-payroll-01", "trigger": "No database", "severity": "High", "event_value": "1"},
    ]))
    folded, = [a for a in actions if a.get("probable_root_cause")]
    assert (folded["ci"], folded["action"]) == ("db-prod-01", "created") and folded["incident"] != created
    assert f"Already open on db-prod-01 and left as it is: {created}" in rows(
        "SELECT description FROM incidents WHERE number = ?", folded["incident"])[0]["description"]
    assert rows("SELECT work_notes, priority FROM incidents WHERE number = ?", created) == [{"work_notes": "", "priority": 4}]


def test_the_priority_follows_the_forecast_when_it_comes_under_a_day(zabbix):
    disk_item(zabbix, points=1450)
    predictions.open_predictions([analyse()])                       # 167 hours away: priority 4
    actions = predictions.open_predictions([analyse(points=1450)])  # 16 hours away
    assert [a["action"] for a in actions] == ["more urgent", "repeat"]
    assert actions[0]["incident"] == "INC0010009" and "priority raised to 3" in actions[0]["detail"]
    incident = rows("SELECT priority, work_notes FROM incidents WHERE number = 'INC0010009'")[0]
    assert incident["priority"] == 3 and "More urgent. Prediction, not a problem in Zabbix yet." in incident["work_notes"]
    assert rows("SELECT severity, occurrences FROM alerts") == [{"severity": 3, "occurrences": 2}]
    again = predictions.open_predictions([analyse(points=1450)])    # said once, then only the counter
    assert [a["action"] for a in again] == ["repeat"]
    assert rows("SELECT work_notes FROM incidents WHERE number = 'INC0010009'")[0] == {"work_notes": incident["work_notes"]}


def test_more_urgent_on_a_persons_ticket_adds_the_note_and_leaves_the_priority(zabbix):
    disk_item(zabbix, host="db-prod-01", points=1450)
    snow.update_incident("INC0010003", priority=4)
    predictions.open_predictions([analyse("db-prod-01")])
    actions = predictions.open_predictions([analyse("db-prod-01", points=1450)])
    assert actions[0]["action"] == "more urgent" and "priority left alone" in actions[0]["detail"]
    incident = rows("SELECT priority, work_notes FROM incidents WHERE number = 'INC0010003'")[0]
    assert incident["priority"] == 4 and "More urgent." in incident["work_notes"]


def test_a_standing_prediction_ends_with_a_note_when_the_threshold_is_reached(zabbix):
    disk_item(zabbix)
    predictions.open_predictions([analyse()])
    actions = predictions.open_predictions([analyse(threshold=80.0)])   # the same key, the value is past it
    assert [(a["action"], a["incident"]) for a in actions] == [("reached", "INC0010009")]
    incident = rows("SELECT state, work_notes FROM incidents WHERE number = 'INC0010009'")[0]
    assert incident["state"] == "New" and "the threshold is reached" in incident["work_notes"]
    assert "this is now for the Zabbix trigger" in incident["work_notes"] and "can probably be resolved" not in incident["work_notes"]
    assert rows("SELECT status FROM alerts") == [{"status": "resolved"}]
    assert predictions.open_predictions([analyse(threshold=80.0)]) == []    # said once


def test_a_crossing_in_a_few_minutes_is_not_already_past(zabbix):
    disk_item(zabbix)
    result = analyse()
    close = time_to_threshold(DISK.values[:1300], 3600, DISK.values[1299] + 0.0002, forecasters.seasonal_trend, 336, 168)
    assert 0 < close.median_hours < 0.05 and not close.reached and close.as_dict()["median_hours"] == 0.0
    assert "in less than 1 h (between now and" in close.text("Disk", "%")
    result["prediction"] = {**close.as_dict(), "text": close.text("Disk", "%")}
    alert = predictions.to_alert(result)
    assert alert.firing and alert.severity == 3
    assert [a["action"] for a in predictions.open_predictions([result])] == ["created"]


def test_a_prediction_incident_that_a_person_resolved_stays_quiet_until_the_forecast_clears(zabbix):
    disk_item(zabbix)
    predictions.open_predictions([analyse()])
    snow.update_incident("INC0010009", state="Resolved", resolution_note="Volume extension is planned for Monday.")
    quiet = predictions.open_predictions([analyse()])
    assert [(a["action"], a["incident"]) for a in quiet] == [("quiet", "INC0010009")]
    assert len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS) + 1
    cleared = predictions.open_predictions([analyse(forecaster="last")])
    assert [(a["action"], a["detail"]) for a in cleared] == [("cleared", alerts.CLOSED_ALREADY)]
    again = predictions.open_predictions([analyse()])               # it cleared once: a new prediction is news again
    assert [(a["action"], a["incident"]) for a in again] == [("created", "INC0010010")]


def test_sizes_out_of_bounds_are_refused_before_anything_is_read(zabbix):
    disk_item(zabbix, points=3)
    before = len(zabbix.calls)
    for bad in ({"days": 0}, {"days": 366}, {"horizon_hours": 0}, {"horizon_hours": 10 ** 8}, {"season_hours": 0}, {"step": 0}):
        with pytest.raises(ValueError, match="must be"):
            analyse(**bad)
    assert len(zabbix.calls) == before
    assert "horizon_hours must be between 1 and 2160" in server.predict_zabbix_metric(
        "db-prod-03", KEY, threshold=95, horizon_hours=10 ** 8)["error"]


def test_a_history_cut_at_the_limit_of_one_call_is_said(zabbix, monkeypatch):
    disk_item(zabbix)
    assert analyse()["notes"] == [n for n in analyse()["notes"] if "limit of one call" not in n]
    monkeypatch.setattr(client, "HISTORY_LIMIT", 500)
    result = analyse()
    assert result["values_read"] == 500 and result["from"] == "2026-11-14 08:00"
    note, = [n for n in result["notes"] if "limit of one call" in n]
    assert "starts at 2026-11-14 08:00 UTC and not 28 days back" in note and note in predictions.render(result)


# the MCP tool

def live_item(fake, host="db-prod-03"):
    """The tool and the command line read up to the present, so this history ends at the current hour."""
    item = fake.add_item(host, KEY, "Disk used on the data volume", units="%")
    shift = int(time.time()) // 3600 * 3600 - DISK.time_of(1299)
    fake.add_history(item, [(clock + shift, value) for clock, value in zip(DISK.timestamps()[:1300], DISK.values)])


def test_tool_returns_the_numbers_and_writes_nothing(zabbix):
    live_item(zabbix)
    result = server.predict_zabbix_metric("db-prod-03", KEY, threshold=95, days=28, season_hours=168, horizon_hours=336)
    assert result["prediction"]["within_horizon"] and result["prediction"]["forecaster"] == "seasonal_trend"
    assert 600 < result["points"] <= 673
    assert rows("SELECT * FROM alerts") == [] and len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS)
    assert "predict_zabbix_metric" not in server.WRITE_TOOLS


def test_tool_without_a_key_lists_the_numeric_items(zabbix):
    disk_item(zabbix, points=3)
    listing = server.predict_zabbix_metric("db-prod-03")
    assert [i["key"] for i in listing["numeric_items"]] == [KEY] and "hint" in listing


def test_tool_errors_come_back_as_data(zabbix, monkeypatch):
    disk_item(zabbix, points=3)
    assert "no item with the key" in server.predict_zabbix_metric("db-prod-03", "nope")["error"]
    assert "not found" in server.predict_zabbix_metric("ghost-99")["error"]
    monkeypatch.setenv("PREDICT_FORECASTER", "crystal-ball")
    disk_item(zabbix, host="db-prod-01")
    monkeypatch.setenv("ZABBIX_TOKEN", "wrong")
    assert "Not authorized" in server.predict_zabbix_metric("db-prod-01", KEY, threshold=95)["error"]


# the command line

ARGS = ["predict.zabbix", "--item", "db-prod-03", KEY, "--threshold", "95", "--days", "28", "--season-hours", "168",
        "--horizon-hours", "336"]


def test_command_line_prints_and_writes_nothing_by_default(zabbix, monkeypatch, capsys):
    live_item(zabbix)
    monkeypatch.setattr("sys.argv", ARGS)
    predictions.main()
    out = capsys.readouterr().out
    assert "is predicted to reach 95 % in about" in out and "Nothing was written." in out
    assert rows("SELECT * FROM alerts") == [] and len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS)


def test_command_line_open_twice_gives_one_incident(zabbix, monkeypatch, capsys):
    live_item(zabbix)
    monkeypatch.setattr("sys.argv", [*ARGS, "--open"])
    predictions.main()
    predictions.main()
    out = capsys.readouterr().out
    assert out.count('"action": "created"') == 1 and out.count('"action": "repeat"') == 1
    assert len(rows("SELECT number FROM incidents")) == len(store.INCIDENTS) + 1
    assert rows("SELECT priority FROM incidents WHERE number = 'INC0010009'")[0]["priority"] >= 3


def test_command_line_stops_with_a_message_when_zabbix_is_not_set(monkeypatch):
    monkeypatch.delenv("ZABBIX_URL", raising=False)
    monkeypatch.setattr("sys.argv", ARGS)
    with pytest.raises(SystemExit, match="ZABBIX_URL is not set"):
        predictions.main()
