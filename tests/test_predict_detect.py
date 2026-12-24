"""Detection on injected anomalies, by the robust rule and by the band of a forecaster."""

import random

import pytest

from predict import detect, forecasters, series
from predict.detect import Finding


def labelled(name="mail_queue"):
    return series.with_anomalies(series.GENERATORS[name](), 400, 150)


def test_finding_says_how_far_outside():
    assert Finding(3, 12.0, 8.0, 6.0, 10.0).excess == 2.0
    assert Finding(3, 4.5, 8.0, 6.0, 10.0).excess == -1.5
    assert Finding(3, 9.0, 8.0, 6.0, 10.0).excess == 0.0
    assert Finding(3, 12.0, 8.0, 6.0, 10.0).as_dict() == {"index": 3, "value": 12.0, "expected": 8.0, "lower": 6.0,
                                                           "upper": 10.0, "excess": 2.0}


def test_the_rule_finds_a_spike_on_a_seasonal_series_and_nothing_else_around_it():
    base = series.mail_queue()
    spiked, label = series.spike(base, 500, 120.0)
    found = detect.seasonal_mad(spiked.values, 24, start=480)
    assert 500 in [f.index for f in found]
    hit = next(f for f in found if f.index == 500)
    assert hit.value == spiked.values[500] and hit.excess > 50 and hit.lower < hit.expected < hit.upper
    assert abs(hit.expected - base.values[500]) < 40      # the expected value is close to what it would have been
    assert detect.seasonal_mad(base.values, 24, start=336) == []   # and the same series without the spike is quiet


def test_the_rule_stays_quiet_on_an_exact_season_and_needs_history():
    wave = [float([10, 20, 40, 20][i % 4]) for i in range(80)]
    assert detect.seasonal_mad(wave, 4) == []
    wave[50] += 5
    assert [f.index for f in detect.seasonal_mad(wave, 4)] == [50]
    wave[9] += 5                                            # too early: not enough earlier errors to judge it
    assert 9 not in [f.index for f in detect.seasonal_mad(wave, 4)]


def test_the_rule_only_looks_at_the_past():
    s, _ = labelled()
    full = [f for f in detect.seasonal_mad(s.values, 24) if f.index < 600]
    assert detect.seasonal_mad(s.values[:600], 24) == full


def test_start_skips_the_older_points():
    s, _ = labelled()
    assert all(f.index >= 700 for f in detect.seasonal_mad(s.values, 24, start=700))


@pytest.mark.parametrize("name", ["seasonal_naive", "seasonal_trend"])
def test_outside_the_band_of_a_forecaster_finds_the_spike(name):
    s, labels = labelled()
    found = detect.outside_forecast(s.values, 24, forecasters.get(name), start=336)
    spike = next(f for f in found if f.index == 400)
    assert spike.excess > 0 and spike.upper < spike.value
    assert all(not f.lower <= f.value <= f.upper for f in found)


def test_detect_is_one_entry_point_for_both():
    s, _ = labelled()
    assert detect.detect(s.values, 24, 336) == detect.seasonal_mad(s.values, 24, 336)
    by_band = detect.detect(s.values, 24, 336, forecasters.get("seasonal_naive"))
    assert by_band == detect.outside_forecast(s.values, 24, forecasters.get("seasonal_naive"), 336)


def test_the_band_detector_asks_only_for_what_was_known():
    seen = []

    def spy(values, horizon, season=24, levels=(0.1, 0.9)):
        seen.append((len(values), horizon, levels))
        return forecasters.Forecast([0.0] * horizon, [-1.0] * horizon, [1.0] * horizon, levels, "spy")

    found = detect.outside_forecast([0.0] * 50 + [5.0] + [0.0] * 9, 24, spy, start=10)
    assert seen == [(10, 24, detect.BAND), (34, 24, detect.BAND), (58, 2, detect.BAND)]
    assert [(f.index, f.excess) for f in found] == [(50, 4.0)]


def test_score_counts_points_and_anomalies():
    labels = [series.Anomaly("spike", 10, 11), series.Anomaly("level_shift", 20, 30)]
    found = [Finding(i, 9.0, 1.0, 0.0, 2.0) for i in (5, 10, 21, 22, 30, 40)]
    result = detect.score(found, labels, start=8)       # 5 is before the start, 30 is just after the shift
    assert (result["reported"], result["true_points"], result["precision"]) == (5, 3, 0.6)
    assert (result["caught"], result["anomalies"], result["recall"]) == (2, 2, 1.0)
    assert result["caught_kinds"] == ["level_shift", "spike"]
    assert detect.score([], labels)["precision"] is None and detect.score([], labels)["recall"] == 0.0


def test_the_rule_on_the_labelled_mail_queue():
    """Pinned so that a change of the rule shows up as a failing test and not as a number that moves."""
    s, labels = labelled()
    result = detect.score(detect.seasonal_mad(s.values, 24, 336), labels, 336)
    assert result["caught_kinds"] == ["flat_line", "level_shift"]
    assert (result["reported"], result["true_points"]) == (79, 21)


def test_the_rule_is_quiet_on_the_clean_series():
    assert detect.seasonal_mad(series.mail_queue().values, 24, 336) == []
    assert detect.seasonal_mad(series.response_time().values, 24, 336) == []
    disk = series.disk_used()
    assert len(detect.seasonal_mad(disk.values, 168, 672)) == 8      # 8 of 1008 points, all false alarms


def stepped(count=6 * 168, seed=7):
    """A count that is 3, and 4 on about 15 % of the hours."""
    rng = random.Random(seed)
    return [3.0 + (rng.random() < 0.15) for _ in range(count)]


def test_a_metric_that_moves_in_steps_does_not_report_its_ordinary_steps():
    """More than half of the errors are the same, the MAD is 0: the band was one value wide and reported every 4."""
    values = stepped()
    assert sum(v == 4.0 for v in values[200:]) > 100
    assert detect.seasonal_mad(values, 24, start=200) == []
    values[700] = 7.0                                        # four steps above: that is not an ordinary step
    found, = detect.seasonal_mad(values, 24, start=200)
    assert (found.index, found.expected, found.lower, found.upper, found.excess) == (700, 3.0, 1.0, 5.0, 2.0)


def test_the_stepped_series_of_the_backtest_is_quiet_when_clean():
    workers = series.worker_count()
    assert set(workers.values) == {8.0, 9.0, 10.0, 11.0}
    assert detect.seasonal_mad(workers.values, 24, 336) == []


def test_robust_scale_has_a_floor_of_half_a_step_and_none_for_an_exact_history():
    assert detect.robust_scale([0.0] * 9 + [1.0], 0.0, [3.0, 4.0]) == 0.5           # MAD 0, half a step
    assert detect.robust_scale([0.0] * 9 + [1.0], 0.0, [3.0]) == pytest.approx(0.12533)   # no step seen: mean deviation
    assert detect.robust_scale([0.25, -0.25, 0.25, -0.25], 0.0, [8.0, 9.0, 10.0]) == 0.5  # a MAD under half a step
    assert detect.robust_scale([2.0, -2.0, 2.0, -2.0], 0.0, [8.0, 9.0]) == pytest.approx(2.9652)  # the MAD when it is larger
    assert detect.robust_scale([0.0] * 10, 0.0, [10.0, 20.0, 40.0]) == 0.0         # exact: its first move is news
    assert detect.robust_scale([1e-12] * 5 + [0.0] * 5, 0.0, [10.0, 20.0], tiny=1e-9) == 0.0


def test_a_history_that_never_moved_reports_its_first_move_whatever_its_size():
    found, = detect.seasonal_mad([42.0] * 500 + [42.01], 24)
    assert found.index == 500 and found.excess == pytest.approx(0.01, abs=1e-6)
