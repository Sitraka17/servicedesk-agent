"""Anomaly detection on a metric, two ways behind one interface. No chat model in either.

    detect(values, season, start=0, forecaster=None) -> list of Finding

  forecaster=None    seasonal_mad: a robust rule. The expected value is a rolling median (the level)
                     plus the median of what the same moment of the season was in earlier seasons.
                     A point is reported when it is further than `threshold` robust standard
                     deviations (1.4826 times the MAD of the errors made at that moment of earlier
                     seasons) from it.
  forecaster=f       outside_forecast: forecast the next points from what was known, report the
                     points that fall outside the band of the forecaster. Works with any forecaster
                     of predict/forecasters.py, the open-weights model included.

Both only look at the past of each point, so the result on a history is the result a live run
would have given. A Finding says which point, what was expected, the band, and how far outside
the value is, in the unit of the metric.

Limits I know about:
- Pointwise rules see a spike well and a slow drift badly: each point of a drift is close to the one before.
- After a level shift the level adapts within half a season, so the rule reports the start of the
  shift and then goes quiet. When the shift ends it reports again.
- A history that never moved, or that repeats its season exactly, has no scale at all: its first
  move is reported, whatever its size.
- On a metric that moves in steps the band is at least two steps wide on each side (see robust_scale),
  so a move of one or two steps is never reported there. The step is read from the values at the same
  moments of earlier seasons. If no two of them are close to each other (very little noise on a steep
  season), the floor is too high for that series: I did not measure that case.
- Past anomalies stay in the history that the next expectation is built on. Medians resist that, a
  forecaster may not.
"""

import statistics
from dataclasses import dataclass

from .forecasters import Forecaster

THRESHOLD = 4.0          # robust standard deviations
PEERS = 8                # how many earlier seasons the expected shape and the error size are taken from
NEIGHBOURS = 2           # points on each side of the same moment that also count for the error size
MIN_ERRORS = 10          # earlier errors needed before a point is judged
BAND = (0.01, 0.99)      # quantiles of the forecast band used for detection


@dataclass(frozen=True)
class Finding:
    index: int
    value: float
    expected: float
    lower: float
    upper: float

    @property
    def excess(self) -> float:
        """How far outside the band, in the unit of the metric. Positive above, negative below."""
        if self.value > self.upper:
            return self.value - self.upper
        if self.value < self.lower:
            return self.value - self.lower
        return 0.0

    def as_dict(self) -> dict:
        return {"index": self.index, "value": round(self.value, 4), "expected": round(self.expected, 4),
                "lower": round(self.lower, 4), "upper": round(self.upper, 4), "excess": round(self.excess, 4)}


def robust_scale(errors: list[float], middle: float, recent: list[float], tiny: float = 0.0) -> float:
    """1.4826 times the MAD of the errors, with a floor for a metric that moves in steps.

    On a count of processes or a percentage with no decimals, the values sit on a grid. The MAD of
    the errors is then 0 or a fraction of one step, the band is narrower than one step, and every
    ordinary step would be reported. So the scale is at least half the smallest step between two
    different values of recent (the values at the same moments of earlier seasons): the band is two
    steps wide on each side or more.
    When the MAD is 0 the mean deviation (times 1.2533, a standard deviation for normal errors)
    counts too. Errors that are all the same, to within tiny, give 0: an exact history has no scale.
    """
    away = [abs(e - middle) for e in errors]
    if max(away) <= tiny:
        return 0.0
    scale = 1.4826 * statistics.median(away)
    if scale == 0:
        scale = 1.2533 * sum(away) / len(away)
    levels = sorted(set(recent))
    step = min((b - a for a, b in zip(levels, levels[1:])), default=0.0)
    return max(scale, step / 2)


def seasonal_mad(values: list[float], season: int, start: int = 0, threshold: float = THRESHOLD) -> list[Finding]:
    """The robust rule. It needs about four seasons of history before the first point it can judge.

    The size of an ordinary error is taken from the same moment of earlier seasons and the two points
    on each side of it, not from the whole history: a queue is noisier at noon than at night, and one
    scale for both would report every busy hour.
    """
    n, findings = len(values), []
    level = [0.0] * n     # median of the season of points before t
    shaped = [0.0] * n    # value minus level
    errors = [None] * n   # value minus expected, from the third season on
    for t in range(season, n):
        level[t] = statistics.median(values[t - season:t])
        shaped[t] = values[t] - level[t]
        if t < 2 * season:
            continue
        peers = [shaped[t - k * season] for k in range(1, PEERS + 1) if t - k * season >= season]
        expected = level[t] + statistics.median(peers)
        errors[t] = values[t] - expected
        if t < start:
            continue
        near = {t - k * season + d for k in range(1, PEERS + 1) for d in range(-NEIGHBOURS, NEIGHBOURS + 1)}
        earlier = [errors[i] for i in near if 0 <= i < t and errors[i] is not None]
        if len(earlier) < MIN_ERRORS:
            continue
        middle = statistics.median(earlier)
        tiny = 1e-9 * max(1.0, abs(expected))
        same_moments = [values[i] for i in near if 0 <= i < t]
        scale = max(robust_scale(earlier, middle, same_moments, tiny), tiny)  # an exact history has no scale
        lower, upper = expected + middle - threshold * scale, expected + middle + threshold * scale
        if not lower <= values[t] <= upper:
            findings.append(Finding(t, values[t], expected + middle, lower, upper))
    return findings


def outside_forecast(values: list[float], season: int, forecaster: Forecaster, start: int = 0,
                     every: int = 24, levels: tuple[float, float] = BAND) -> list[Finding]:
    """Forecast `every` points at a time from what was known before them, report the points outside the band."""
    findings = []
    origin = max(start, 2)
    while origin < len(values):
        steps = min(every, len(values) - origin)
        forecast = forecaster(values[:origin], steps, season, levels)
        for h in range(steps):
            value = values[origin + h]
            if not forecast.lower[h] <= value <= forecast.upper[h]:
                findings.append(Finding(origin + h, value, forecast.median[h], forecast.lower[h], forecast.upper[h]))
        origin += steps
    return findings


def detect(values: list[float], season: int, start: int = 0, forecaster: Forecaster | None = None) -> list[Finding]:
    """One entry point: the robust rule without a forecaster, the forecast band with one."""
    if forecaster is None:
        return seasonal_mad(values, season, start)
    return outside_forecast(values, season, forecaster, start)


def score(findings: list[Finding], labels: list, start: int = 0) -> dict:
    """Compare findings with the injected anomalies (objects with kind, start, end).

    precision: share of the reported points that are inside a labelled anomaly.
    recall: share of the anomalies with at least one reported point inside them.
    A point reported after an anomaly has ended counts as wrong, also when it is its echo.
    """
    points = [f.index for f in findings if f.index >= start]
    inside = [p for p in points if any(a.start <= p < a.end for a in labels)]
    caught = [a for a in labels if any(a.start <= p < a.end for p in points)]
    return {
        "reported": len(points),
        "true_points": len(inside),
        "precision": len(inside) / len(points) if points else None,
        "anomalies": len(labels),
        "caught": len(caught),
        "recall": len(caught) / len(labels) if labels else None,
        "caught_kinds": sorted(a.kind for a in caught),
    }
