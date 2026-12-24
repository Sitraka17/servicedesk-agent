"""Time until a metric crosses a threshold, for any forecaster, with an interval.

    time_to_threshold(values, step, threshold, forecaster, horizon, season) -> Crossing

The forecaster gives a median and a band. The crossing of the median is the estimate. For a threshold
above the values, the upper quantile crosses first, which gives the earliest time, and the lower
quantile gives the latest. When a path does not cross inside the horizon the field is None, and the
text says "not within the horizon". It does not extrapolate further than it was asked to.

Zabbix timeleft() answers the same question with a curve fit, one number and no interval, and returns
1.79E+308 when the threshold is never reached.
"""

from dataclasses import dataclass

from .forecasters import LEVELS, Forecaster


@dataclass(frozen=True)
class Crossing:
    threshold: float
    direction: str               # "above" or "below"
    last_value: float
    horizon_hours: float
    median_hours: float | None   # None: not within the horizon
    earliest_hours: float | None
    latest_hours: float | None
    levels: tuple[float, float]
    forecaster: str

    @property
    def within_horizon(self) -> bool:
        return self.median_hours is not None

    @property
    def reached(self) -> bool:
        """The last known value is at the threshold already. A crossing in two minutes is not that."""
        return self.median_hours == 0

    def as_dict(self) -> dict:
        def hours(x):
            return None if x is None else round(x, 1)

        return {"threshold": self.threshold, "direction": self.direction, "last_value": round(self.last_value, 4),
                "within_horizon": self.within_horizon, "reached": self.reached,
                "horizon_hours": hours(self.horizon_hours),
                "median_hours": hours(self.median_hours), "earliest_hours": hours(self.earliest_hours),
                "latest_hours": hours(self.latest_hours),
                "interval": f"{self.levels[0]:g} to {self.levels[1]:g} quantiles", "forecaster": self.forecaster}

    def text(self, what: str = "The value", unit: str = "") -> str:
        """One sentence a person can read, with the interval and the forecaster."""
        limit = f"{self.threshold:g}{' ' + unit if unit else ''}"
        if not self.within_horizon:
            maybe = (f" The {self.levels[1 if self.direction == 'above' else 0]:g} quantile reaches it after "
                     f"{self.earliest_hours:.0f} h." if self.earliest_hours is not None else "")
            return (f"{what} is not predicted to reach {limit} within the horizon of {self.horizon_hours:.0f} h "
                    f"(forecaster {self.forecaster}).{maybe}")
        if self.reached:
            return f"{what} is already at {self.last_value:g}, past {limit}."
        when = "less than 1 h" if self.median_hours < 1 else f"about {self.median_hours:.0f} h"
        early = "now" if self.earliest_hours < 0.5 else f"{self.earliest_hours:.0f} h"
        late = f"{self.latest_hours:.0f} h" if self.latest_hours is not None else f"more than {self.horizon_hours:.0f} h"
        return (f"{what} is predicted to reach {limit} in {when} (between {early} and {late}, "
                f"{self.levels[0]:g} to {self.levels[1]:g} quantiles, forecaster {self.forecaster}).")


def first_crossing(last: float, path: list[float], threshold: float) -> float | None:
    """Steps until the path reaches the threshold from below, with a straight line between two points.

    0 when the last known value is there already, None when the path stays under it.
    """
    if last >= threshold:
        return 0.0
    before = last
    for h, value in enumerate(path):
        if value >= threshold:
            return h + (threshold - before) / (value - before)
        before = value
    return None


def time_to_threshold(values: list[float], step: int, threshold: float, forecaster: Forecaster, horizon: int,
                      season: int = 24, levels: tuple[float, float] = LEVELS, direction: str = "above") -> Crossing:
    """When does the forecast cross the threshold? step is in seconds, horizon in steps.

    direction "below" is for a metric that runs out, like free space: the series is mirrored.
    """
    if direction not in ("above", "below"):
        raise ValueError('direction must be "above" or "below".')
    forecast = forecaster(values, horizon, season, levels)
    sign = 1.0 if direction == "above" else -1.0
    early_path, late_path = (forecast.upper, forecast.lower) if direction == "above" else (forecast.lower, forecast.upper)

    def hours(path: list[float]) -> float | None:
        steps = first_crossing(sign * values[-1], [sign * v for v in path], sign * threshold)
        return None if steps is None else steps * step / 3600

    return Crossing(threshold, direction, values[-1], horizon * step / 3600, hours(forecast.median),
                    hours(early_path), hours(late_path), tuple(forecast.levels), forecast.forecaster)
