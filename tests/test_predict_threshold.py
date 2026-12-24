"""Time until a threshold: exact on a line, honest when the horizon is too short."""

import pytest

from predict import forecasters, series
from predict.predict import first_crossing, time_to_threshold

LINE = [50 + 0.5 * i for i in range(100)]      # last value 99.5 at index 99, 120 is reached at index 140


def test_first_crossing_interpolates_between_two_points():
    assert first_crossing(1.0, [2.0, 3.0, 4.0], 3.0) == 2.0
    assert first_crossing(1.0, [2.0, 3.0, 4.0], 2.5) == 1.5
    assert first_crossing(1.0, [2.0, 3.0, 4.0], 1.5) == 0.5
    assert first_crossing(5.0, [2.0, 3.0], 4.0) == 0.0          # there already
    assert first_crossing(1.0, [2.0, 3.0], 9.0) is None


def test_exact_line_gives_the_exact_time():
    c = time_to_threshold(LINE, 3600, 120.0, forecasters.linear, horizon=72)
    assert c.within_horizon and c.median_hours == pytest.approx(41.0)
    assert c.earliest_hours == pytest.approx(41.0) and c.latest_hours == pytest.approx(41.0)
    assert (c.forecaster, c.direction, c.horizon_hours, c.last_value) == ("linear", "above", 72.0, 99.5)
    assert c.as_dict()["median_hours"] == 41.0 and c.as_dict()["interval"] == "0.1 to 0.9 quantiles"
    assert "in about 41 h (between 41 h and 41 h, 0.1 to 0.9 quantiles, forecaster linear)" in c.text("Disk", "%")


def test_the_step_is_taken_into_account():
    c = time_to_threshold(LINE, 300, 120.0, forecasters.linear, horizon=72)   # one point every 5 minutes
    assert c.median_hours == pytest.approx(41 * 300 / 3600) and c.horizon_hours == 6.0


def test_not_within_the_horizon_is_said_as_it_is():
    c = time_to_threshold(LINE, 3600, 120.0, forecasters.linear, horizon=24)
    assert not c.within_horizon and c.median_hours is None and c.earliest_hours is None and c.latest_hours is None
    assert c.as_dict()["within_horizon"] is False
    assert c.text("Disk", "%") == "Disk is not predicted to reach 120 % within the horizon of 24 h (forecaster linear)."
    flat = time_to_threshold([5.0] * 50, 3600, 9.0, forecasters.last_value, horizon=500)
    assert not flat.within_horizon


def test_already_past_the_threshold():
    c = time_to_threshold(LINE, 3600, 90.0, forecasters.linear, horizon=24)
    assert c.median_hours == 0 and "already at 99.5, past 90 %" in c.text("Disk", "%")


def test_below_is_for_a_metric_that_runs_out():
    free = [100 - 0.5 * i for i in range(100)]     # 50.5 at index 99, 30 at index 140
    c = time_to_threshold(free, 3600, 30.0, forecasters.linear, horizon=72, direction="below")
    assert c.median_hours == pytest.approx(41.0) and c.direction == "below"
    with pytest.raises(ValueError):
        time_to_threshold(free, 3600, 30.0, forecasters.linear, horizon=72, direction="sideways")


def test_the_interval_comes_from_the_two_quantiles():
    noisy = [50 + 0.5 * i + (3 if i % 2 else -3) for i in range(100)]
    c = time_to_threshold(noisy, 3600, 120.0, forecasters.linear, horizon=96)
    assert c.earliest_hours < c.median_hours < c.latest_hours
    assert c.latest_hours - c.earliest_hours == pytest.approx(12.0, abs=1.5)   # a band of plus or minus 3 on a slope of 0.5


def test_the_median_can_miss_while_the_upper_quantile_gets_there():
    disk = series.disk_used().values[:1300]
    c = time_to_threshold(disk, 3600, 95.0, forecasters.seasonal_naive, horizon=336, season=168)
    assert not c.within_horizon and c.earliest_hours is not None
    assert "not predicted to reach 95 % within the horizon of 336 h" in c.text("Disk", "%")
    assert "The 0.9 quantile reaches it after" in c.text("Disk", "%")


def test_seasonal_trend_on_the_fictional_disk_is_within_a_day_of_the_truth():
    disk = series.disk_used()
    reached = next(i for i, v in enumerate(disk.values) if v >= 95)
    c = time_to_threshold(disk.values[:1300], disk.step, 95.0, forecasters.seasonal_trend, 336, disk.season)
    assert abs(c.median_hours - (reached - 1299)) < 24
