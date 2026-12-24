"""The fictional series and the injected anomalies: same numbers on every run, labels that say what was done."""

import pytest

from predict import series
from servicenow_mcp import store


@pytest.mark.parametrize("name", sorted(series.GENERATORS))
def test_generators_are_deterministic_and_use_cis_of_the_seed_data(name):
    first, second = series.GENERATORS[name](), series.GENERATORS[name]()
    assert first == second and len(first) >= 6 * 168
    assert first.host in {ci[0] for ci in store.CIS}
    assert first.step == series.HOUR and first.start == series.MONDAY


def test_another_seed_gives_another_series():
    assert series.disk_used(seed=1).values != series.disk_used(seed=2).values


def test_disk_grows_towards_full_with_a_weekly_cleanup():
    disk = series.disk_used()
    assert disk.season == 168 and disk.unit == "%"
    assert disk.values[0] < 70 and max(disk.values) <= 100
    reached = next(i for i, v in enumerate(disk.values) if v >= 95)
    assert 8 * 168 < reached < 9 * 168                      # during the ninth week
    cleanup = 6 * 24 + 3                                    # Sunday 03:00 of the first week
    assert disk.values[cleanup - 1] - disk.values[cleanup] > 1.5


def test_mail_queue_and_response_time_follow_office_hours():
    queue, response = series.mail_queue(), series.response_time()
    night = [queue.values[d * 24 + 3] for d in range(42)]
    noon = [queue.values[d * 24 + 13] for d in range(42)]
    assert max(night) < 40 and min(noon) > 150 and min(queue.values) >= 0
    assert all(v == int(v) for v in queue.values)
    assert sum(response.values[13::24]) > sum(response.values[3::24]) and min(response.values) > 0


def test_series_times_and_head():
    disk = series.disk_used()
    assert disk.time_of(24) == series.MONDAY + series.DAY
    assert disk.timestamps()[:2] == [series.MONDAY, series.MONDAY + 3600]
    assert len(disk.head(100)) == 100 and disk.head(100).values == disk.values[:100]


def test_injectors_change_a_copy_and_label_it():
    base = series.mail_queue()
    spiked, label = series.spike(base, 500, 80.0)
    assert label == series.Anomaly("spike", 500, 501)
    assert spiked.values[500] == base.values[500] + 80 and spiked.values[499] == base.values[499]
    assert base.values == series.mail_queue().values       # the original is untouched

    shifted, label = series.level_shift(base, 500, 30.0, 48)
    assert (label.kind, label.start, label.end) == ("level_shift", 500, 548)
    assert [s - b for s, b in zip(shifted.values[499:549], base.values[499:549])] == [0] + [30.0] * 48 + [0]

    drifted, label = series.slow_drift(base, 500, 96, 48.0)
    assert (label.kind, label.end) == ("slow_drift", 596)
    assert drifted.values[500] - base.values[500] == pytest.approx(0.5)
    assert drifted.values[595] - base.values[595] == pytest.approx(48.0) and drifted.values[596] == base.values[596]

    stuck, label = series.flat_line(base, 500, 48)
    assert (label.kind, label.end) == ("flat_line", 548)
    assert set(stuck.values[500:548]) == {base.values[500]} and stuck.values[548] == base.values[548]


def test_with_anomalies_gives_one_of_each_kind_sized_from_the_noise():
    base = series.response_time()
    noise = series.spread(base)
    assert 0.03 < noise < 0.15                              # the generator's noise is about 12 % of 0.6 to 0.85 s
    changed, labels = series.with_anomalies(base, 400, 150)
    assert [(a.kind, a.start) for a in labels] == [("spike", 400), ("level_shift", 550), ("slow_drift", 700), ("flat_line", 850)]
    assert changed.values[400] - base.values[400] == pytest.approx(8 * noise)
    assert changed.values[:400] == base.values[:400]


def test_resample_averages_buckets_and_counts_the_holes():
    points = [(7200 + 10, 4.0), (10, 1.0), (1800, 3.0), (4 * 3600 + 5, 8.0)]
    assert series.resample(points, 3600) == (0, [2.0, 2.0, 4.0, 4.0, 8.0], 2)
    assert series.resample([], 3600) == (0, [], 0)
    assert series.resample([(3600 * 5 + 30, 1.5)], 3600) == (3600 * 5, [1.5], 0)


def test_the_stepped_series_is_whole_numbers_that_mostly_repeat_and_takes_a_given_noise():
    workers = series.worker_count()
    assert len(workers) == 6 * 168 and workers.host == "app-payroll-01" and workers == series.worker_count()
    assert all(v == int(v) for v in workers.values) and series.spread(workers) == 0
    same = sum(workers.values[i] == workers.values[i - 24] for i in range(24, len(workers)))
    assert same > 0.5 * (len(workers) - 24)
    changed, labels = series.with_anomalies(workers, 400, 150, noise=0.5)
    assert changed.values[400] == workers.values[400] + 4 and [a.kind for a in labels][0] == "spike"
    assert series.with_anomalies(workers, 400, 150)[0].values[400] == workers.values[400]   # measured noise 0: no spike
