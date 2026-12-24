"""The backtest runs on the built-in forecasters alone and reports what it measured."""

import os

import pytest

from predict import backtest, forecasters, series


def test_accuracy_of_a_forecaster_against_seasonal_naive():
    mail = series.mail_queue()
    naive = backtest.accuracy(mail, forecasters.seasonal_naive)
    last = backtest.accuracy(mail, forecasters.last_value)
    assert naive["origins"] == 13 and 0 < naive["coverage"] <= 1 and naive["ms"] >= 0
    assert 0.5 < naive["mase"] < 1.5                        # seasonal naive against its own in-sample error
    assert last["mae"] > 3 * naive["mae"]                   # the last value knows nothing about office hours


def test_threshold_times_count_answers_misses_and_false_alarms():
    disk = series.disk_used()
    flat = backtest.threshold_times(disk, forecasters.last_value)
    trend = backtest.threshold_times(disk, forecasters.seasonal_trend)
    assert flat["due"] == trend["due"] == 14 and flat["quiet"] == trend["quiet"] == 20
    assert flat["answered"] == 0 and flat["mae_hours"] is None and flat["false_alarms"] == 0
    assert trend["answered"] == 14 and trend["mae_hours"] < 12 and trend["in_interval"] <= 14
    assert flat["signed_hours"] is None and flat["open_ended"] == 0


def test_an_open_ended_interval_is_counted_apart_and_the_error_has_a_sign():
    line = backtest.threshold_times(series.disk_used(), forecasters.linear)
    assert (line["answered"], line["open_ended"], line["in_interval"]) == (13, 2, 11)
    assert line["in_interval"] + line["open_ended"] <= line["answered"]
    assert line["signed_hours"] == pytest.approx(line["mae_hours"]) and line["signed_hours"] > 24   # always too late
    trend = backtest.threshold_times(series.disk_used(), forecasters.seasonal_trend)
    assert trend["open_ended"] == 0 and -12 < trend["signed_hours"] < 0


def test_a_flat_history_has_no_mase_and_does_not_stop_the_backtest():
    flat = series.Series("db-prod-03", "demo.flat", "Flat", "", series.MONDAY, 3600, [5.0] * 900, season=24)
    result = backtest.accuracy(flat, forecasters.linear)
    assert result["origins"] == 8 and result["mae"] == 0 and result["mase"] is None and result["coverage"] == 1
    report = backtest.render({"accuracy": {("flat", "linear"): result}, "threshold": {}, "detection": {}}, "x")
    assert "| flat | linear | 8 | 0.000 | - | 100 % |" in report


def test_the_stepped_series_has_its_own_table():
    naive = forecasters.seasonal_naive
    result = backtest.stepped({"seasonal_mad (no forecaster)": lambda v, season, start: backtest.detect.seasonal_mad(v, season, start),
                               "outside the band of seasonal_naive":
                                   lambda v, season, start: backtest.detect.outside_forecast(v, season, naive, start)})
    rule = result["seasonal_mad (no forecaster)"]
    assert (rule["judged"], rule["clean"], rule["anomalies"]) == (672, 0, 4)
    assert rule["caught"] == len(rule["kinds"].split(", ")) and "spike" in rule["kinds"]
    report = backtest.render({"accuracy": {}, "threshold": {}, "detection": {}, "stepped": result}, "x")
    assert "## 4. A metric that moves in steps" in report and "a spike of 4 processes" in report
    assert f"| seasonal_mad (no forecaster) | 0 | {rule['reported']} |" in report


def test_the_report_says_how_large_the_missed_spike_really_is():
    spike = backtest.spike_facts()
    assert spike["hour"] == 16 and 2.5 < spike["size"] / spike["hour_sd"] < 3.5     # not smaller than the noise of its hour
    assert 3.5 < spike["distance"] < backtest.detect.THRESHOLD                      # it stays just under the threshold
    report = backtest.render({"accuracy": {}, "threshold": {}, "detection": {}, "spike": spike}, "x")
    assert "times the standard deviation of the clean series at that hour" in report and "which needs 4." in report


def test_a_run_without_the_model_never_replaces_a_file_that_has_its_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(backtest, "HERE", str(tmp_path))
    latest = tmp_path / "results" / "latest.md"
    assert backtest.target(["linear"]) == str(latest)                 # nothing there yet
    os.makedirs(latest.parent)
    latest.write_text("| disk_used | linear | 41 |\n")
    assert backtest.target(["linear"]) == str(latest)                 # only built-in rows: it can be replaced
    latest.write_text("| disk_used | linear | 41 |\n| disk_used | chronos | 41 |\n")
    assert backtest.target(["last", "linear"]) == str(tmp_path / "results" / "latest-builtin.md")
    assert backtest.target(["linear", "chronos"]) == str(latest)      # a run with the model replaces it


def test_run_and_render_with_two_forecasters():
    results = backtest.run(["seasonal_naive", "linear"])
    assert set(results["accuracy"]) == {(s, f) for s in series.GENERATORS for f in ("seasonal_naive", "linear")}
    assert list(results["detection"]) == ["seasonal_mad (no forecaster)", "outside the band of seasonal_naive",
                                          "outside the band of linear"]
    assert all(r["anomalies"] == 12 and sum(r["by_kind"].values()) == r["caught"] for r in results["detection"].values())
    report = backtest.render(results, "uv run python -m predict.backtest --forecaster seasonal_naive linear")
    assert "Command: `uv run python -m predict.backtest --forecaster seasonal_naive linear`" in report
    assert "| disk_used | linear |" in report and "| seasonal_mad (no forecaster) |" in report
    assert "fictional" in report and "\u2014" not in report
    assert "Hardware: " in report and " cores" in report
    assert "No open-weights model in this run, only the built-in forecasters." in report


def test_the_report_names_the_model_its_licence_and_its_device(monkeypatch):
    loaded = []
    monkeypatch.setattr(backtest.openweights, "load", lambda name=None: loaded.append(name))
    monkeypatch.delenv("PREDICT_MODEL", raising=False)
    monkeypatch.delenv("PREDICT_DEVICE", raising=False)
    line, = backtest.model_lines(["linear", "chronos"])
    assert loaded == ["amazon/chronos-3-tiny"]
    assert 'open-weights model amazon/chronos-3-tiny, licence Apache-2.0' in line
    assert 'on the device "cpu", zero-shot' in line and "loading the model took" in line
    assert backtest.model_lines(["linear"]) == ["No open-weights model in this run, only the built-in forecasters."]
    report = backtest.render({"model": [line], "accuracy": {}, "threshold": {}, "detection": {}}, "x")
    assert line in report and report.index("Hardware: ") < report.index(line)
