"""Each built-in forecaster on a series whose future is known, and the registry."""

import pytest

from predict import forecasters, openweights, series
from predict.forecasters import Forecast, last_value, linear, quantile, seasonal_naive, seasonal_trend

LINE = [10 + 0.5 * i for i in range(100)]
WAVE = [float([0, 2, 4, 2][i % 4]) for i in range(40)]
BOTH = [3 + 0.25 * i + [0, 2, 4, 2][i % 4] for i in range(40)]


def test_quantile_interpolates():
    assert quantile([1, 2, 3, 4, 5], 0.5) == 3 and quantile([4, 1, 3, 2], 0.5) == 2.5
    assert quantile([1, 2, 3, 4, 5], 0) == 1 and quantile([1, 2, 3, 4, 5], 1) == 5
    assert quantile([10, 20], 0.25) == 12.5 and quantile([], 0.5) == 0.0


def test_last_value_repeats_and_its_band_widens_with_the_horizon():
    f = last_value([1.0, 2.0, 1.0, 2.0, 1.0, 3.0] * 5, 4)
    assert f.median == [3.0] * 4 and f.forecaster == "last"
    assert all(lo <= m <= hi for lo, m, hi in zip(f.lower, f.median, f.upper))
    walk = [float(i % 7 + i // 7) for i in range(70)]
    wide = last_value(walk, 20)
    assert wide.upper[19] - wide.lower[19] > wide.upper[0] - wide.lower[0]


def test_seasonal_naive_repeats_the_last_season_exactly():
    f = seasonal_naive(WAVE, 6, season=4)
    assert f.median == [0, 2, 4, 2, 0, 2] and f.lower == f.median == f.upper
    assert seasonal_naive([5.0, 6.0], 3, season=4).forecaster == "last"   # less than one season: falls back


def test_seasonal_naive_misses_a_trend_by_one_season_of_growth():
    f = seasonal_naive(LINE, 4, season=4)
    assert [m - (10 + 0.5 * (100 + h)) for h, m in enumerate(f.median)] == [-2.0] * 4


def test_linear_continues_an_exact_line_with_a_band_of_zero():
    f = linear(LINE, 5)
    assert f.median == pytest.approx([60, 60.5, 61, 61.5, 62])
    assert f.lower == pytest.approx(f.median) and f.upper == pytest.approx(f.median)
    assert forecasters.fit_line(LINE) == pytest.approx((10, 0.5))
    assert forecasters.fit_line([7.0]) == (7.0, 0.0)


def test_linear_reads_a_season_as_noise():
    f = linear(WAVE, 4, season=4)
    assert max(f.median) - min(f.median) < 0.5              # the wave of 4 is gone from the forecast
    assert f.upper[0] - f.lower[0] > 2                      # and sits in the band


def test_seasonal_trend_gets_a_line_plus_a_season_exactly():
    f = seasonal_trend(BOTH, 8, season=4)
    assert f.median == pytest.approx([3 + 0.25 * (40 + h) + [0, 2, 4, 2][h % 4] for h in range(8)])
    assert f.upper == pytest.approx(f.median) and f.forecaster == "seasonal_trend"
    assert seasonal_trend(LINE[:7], 2, season=4).forecaster == "linear"   # less than two seasons: the plain line


def test_bands_hold_the_median_and_follow_the_levels():
    disk = series.disk_used().values[:700]
    for name, forecast in forecasters.BUILT_IN.items():
        narrow, wide = forecast(disk, 24, 168, (0.25, 0.75)), forecast(disk, 24, 168, (0.01, 0.99))
        assert isinstance(narrow, Forecast) and narrow.levels == (0.25, 0.75) and len(narrow.median) == 24
        assert all(lo <= m <= hi for lo, m, hi in zip(wide.lower, wide.median, wide.upper)), name
        assert all(w <= n for w, n in zip(wide.lower, narrow.lower)) and all(w >= n for w, n in zip(wide.upper, narrow.upper))


def test_registry_picks_by_name_and_by_environment(monkeypatch):
    monkeypatch.delenv("PREDICT_FORECASTER", raising=False)
    assert forecasters.get() is seasonal_trend and forecasters.get("linear") is linear
    monkeypatch.setenv("PREDICT_FORECASTER", "seasonal_naive")
    assert forecasters.get() is seasonal_naive and forecasters.get("last") is last_value
    with pytest.raises(ValueError, match="Unknown forecaster 'prophet'. Known: last, seasonal_naive, linear"):
        forecasters.get("prophet")


def test_registry_takes_a_forecaster_of_your_own(monkeypatch):
    def flat(values, horizon, season=24, levels=(0.1, 0.9)):
        return Forecast([0.0] * horizon, [0.0] * horizon, [0.0] * horizon, levels, "flat")

    monkeypatch.setattr(forecasters, "_registered", {})
    forecasters.register("flat", flat)
    assert forecasters.get("flat") is flat and "flat" in forecasters.names()


def test_the_model_is_listed_only_when_its_extra_is_installed(monkeypatch):
    monkeypatch.setattr(openweights, "installed", lambda: False)
    assert forecasters.names() == ["last", "seasonal_naive", "linear", "seasonal_trend"]
    monkeypatch.setattr(openweights, "installed", lambda: True)
    assert forecasters.names()[-1] == "chronos"
