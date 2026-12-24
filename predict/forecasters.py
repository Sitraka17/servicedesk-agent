"""Forecasters behind one small interface, and a registry to pick one by name.

A forecaster is a plain function:

    forecast(values, horizon, season, levels=(0.1, 0.9)) -> Forecast

values is the history as floats at a regular step, horizon a number of steps ahead, season the number
of points in one season (24 for hourly data with a daily pattern), levels the two quantiles of the
band. The answer has three lists of horizon numbers: the median, the lower and the upper quantile.

The four built-in ones need nothing but the standard library:

  last            the last value, repeated
  seasonal_naive  the same moment one season ago
  linear          a straight line fitted by least squares. This is the idea behind the Zabbix functions
                  forecast() and timeleft() with their default "linear" fit. Zabbix returns one number
                  and no band; the band here is my addition.
  seasonal_trend  a straight line plus the median shape of one season

Their bands come from the errors the same method made on the history it was given, so they say
"this is how wrong this method was before" and nothing more. They are not a probability model.

"chronos" is the open-weights model of openweights.py. It is listed only when its optional extra is
installed. PREDICT_FORECASTER picks the default name, register() adds another function.
"""

import math
import os
from dataclasses import dataclass
from typing import Callable

LEVELS = (0.1, 0.9)
DEFAULT = "seasonal_trend"


@dataclass(frozen=True)
class Forecast:
    median: list[float]
    lower: list[float]
    upper: list[float]
    levels: tuple[float, float]
    forecaster: str


Forecaster = Callable[..., Forecast]


def quantile(numbers: list[float], q: float) -> float:
    """Empirical quantile with linear interpolation between the two nearest values."""
    ordered = sorted(numbers)
    if not ordered:
        return 0.0
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _band(median: list[float], errors_at, levels, name: str) -> Forecast:
    """Add to each step of the median the two quantiles of the errors seen at that step."""
    lower, upper, cache = [], [], {}
    for h, value in enumerate(median):
        errors = errors_at(h)
        if id(errors) not in cache:
            cache[id(errors)] = (quantile(errors, levels[0]), quantile(errors, levels[1])) if errors else (0.0, 0.0)
        low, high = cache[id(errors)]
        lower.append(value + min(low, 0.0))
        upper.append(value + max(high, 0.0))
    return Forecast(median, lower, upper, tuple(levels), name)


def last_value(values: list[float], horizon: int, season: int = 24, levels=LEVELS) -> Forecast:
    """The last value for every step. The band at step h is how much the series moved over h steps before."""
    n, moves = len(values), {}

    def errors_at(h: int) -> list[float]:
        lag = max(1, min(h + 1, n - 1))
        if lag not in moves:
            moves[lag] = [values[i] - values[i - lag] for i in range(lag, n)]
        return moves[lag]

    return _band([values[-1]] * horizon, errors_at, levels, "last")


def seasonal_naive(values: list[float], horizon: int, season: int = 24, levels=LEVELS) -> Forecast:
    """The value one season before. With less than one season of history it falls back to the last value."""
    n = len(values)
    if n <= season:
        return last_value(values, horizon, season, levels)
    median = [values[n - season + h % season] for h in range(horizon)]
    moves = {}

    def errors_at(h: int) -> list[float]:
        lag = season * (h // season + 1)
        while lag > season and lag >= n:
            lag -= season
        if lag not in moves:
            moves[lag] = [values[i] - values[i - lag] for i in range(lag, n)]
        return moves[lag]

    return _band(median, errors_at, levels, "seasonal_naive")


def fit_line(values: list[float]) -> tuple[float, float]:
    """Least squares on the indexes 0, 1, 2...: returns (value at index 0, slope per step)."""
    n = len(values)
    if n < 2:
        return (values[0] if values else 0.0), 0.0
    mean_x, mean_y = (n - 1) / 2, sum(values) / n
    slope = sum((i - mean_x) * (v - mean_y) for i, v in enumerate(values)) / sum((i - mean_x) ** 2 for i in range(n))
    return mean_y - slope * mean_x, slope


def linear(values: list[float], horizon: int, season: int = 24, levels=LEVELS) -> Forecast:
    """A straight line through the whole history, continued.

    Same idea as Zabbix forecast(/host/key,period,time) and timeleft() with the default linear fit:
    the result depends on the window you give it, and a season in the data is read as noise.
    The band is the spread of the history around the line. It does not widen with the horizon.
    """
    n = len(values)
    start, slope = fit_line(values)
    errors = [v - (start + slope * i) for i, v in enumerate(values)]
    return _band([start + slope * (n + h) for h in range(horizon)], lambda h: errors, levels, "linear")


def seasonal_trend(values: list[float], horizon: int, season: int = 24, levels=LEVELS) -> Forecast:
    """A straight line plus the median shape of one season, fitted on the last whole seasons.

    The slope is the median change from one season to the next, so the shape of the season cannot
    tilt it and one odd week does not move it. Needs two seasons of history, otherwise it is the
    plain line.
    """
    cycles = len(values) // season if season > 1 else 0
    if cycles < 2:
        return linear(values, horizon, season, levels)
    window = values[-cycles * season:]
    slope = quantile([window[i] - window[i - season] for i in range(season, len(window))], 0.5) / season
    flat = [v - slope * i for i, v in enumerate(window)]
    shape = [quantile(flat[phase::season], 0.5) for phase in range(season)]
    errors = [f - shape[i % season] for i, f in enumerate(flat)]
    median = [slope * (len(window) + h) + shape[h % season] for h in range(horizon)]
    return _band(median, lambda h: errors, levels, "seasonal_trend")


BUILT_IN: dict[str, Forecaster] = {
    "last": last_value,
    "seasonal_naive": seasonal_naive,
    "linear": linear,
    "seasonal_trend": seasonal_trend,
}
_registered: dict[str, Forecaster] = {}
MODEL = "chronos"  # the open-weights model, loaded only when asked for


def register(name: str, forecaster: Forecaster):
    """Add a forecaster of your own under a name, for example the adapter of another model."""
    _registered[name] = forecaster


def names() -> list[str]:
    """Every forecaster that can run here: the built-in ones, the registered ones, the model if installed."""
    from . import openweights

    return [*BUILT_IN, *_registered, *([MODEL] if openweights.installed() else [])]


def get(name: str | None = None) -> Forecaster:
    """Pick a forecaster by name. Without a name: PREDICT_FORECASTER, then seasonal_trend."""
    name = (name or os.environ.get("PREDICT_FORECASTER", "") or DEFAULT).strip()
    if name in BUILT_IN:
        return BUILT_IN[name]
    if name in _registered:
        return _registered[name]
    if name == MODEL:
        from . import openweights

        return openweights.forecaster()
    raise ValueError(f"Unknown forecaster {name!r}. Known: {', '.join([*BUILT_IN, *_registered, MODEL])}.")
