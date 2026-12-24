"""A tiny series type, fictional metric histories for the CIs of servicenow_mcp/store.py, and labelled anomalies.

Everything here is invented and deterministic: the same seed gives the same numbers on every machine,
so the backtest can be run again and compared. No real server was measured.

  disk_used()      db-prod-01     disk used in %, grows towards full, weekly pattern (logs pile up, Sunday cleanup)
  mail_queue()     mail-ex-01     messages in the queue, daily season (office hours)
  response_time()  web-portal-01  seconds, daily season and a noisy right tail
  worker_count()   app-payroll-01 a count of processes: whole numbers, the same value most of the time

The injectors (spike, level_shift, slow_drift, flat_line) change a copy of a series and return the label
of what they did, so a detector can be scored against something known.
"""

import math
import random
import statistics
from dataclasses import dataclass, replace

HOUR, DAY, WEEK = 3600, 86400, 604800
MONDAY = 1791763200  # 2026-10-12 00:00:00 UTC, a Monday


@dataclass(frozen=True)
class Series:
    """Values at a regular step. start and step are in seconds, season is a number of points."""
    host: str
    key: str
    name: str
    unit: str
    start: int
    step: int
    values: list[float]
    season: int = 24

    def __len__(self) -> int:
        return len(self.values)

    def time_of(self, index: int) -> int:
        return self.start + index * self.step

    def timestamps(self) -> list[int]:
        return [self.time_of(i) for i in range(len(self.values))]

    def head(self, count: int) -> "Series":
        """The first count points, what was known at that moment."""
        return replace(self, values=self.values[:count])


@dataclass(frozen=True)
class Anomaly:
    """What an injector did: its kind and the indexes it touched, end not included."""
    kind: str
    start: int
    end: int


def disk_used(weeks: int = 10, seed: int = 1) -> Series:
    """Disk used on db-prod-01, in %, one point per hour.

    It grows 0.02 points per hour, logs add 0.012 more per hour and a cleanup removes them every Sunday
    at 03:00, which makes a weekly sawtooth of about 2 points. With the defaults it passes 95 % in week 9.
    """
    rng = random.Random(seed)
    values = []
    for t in range(weeks * 168):
        since_cleanup = (t - (6 * 24 + 3)) % 168  # hours since Sunday 03:00
        values.append(round(min(100.0, 64 + 0.02 * t + 0.012 * since_cleanup + rng.gauss(0, 0.08)), 3))
    return Series("db-prod-01", "vfs.fs.pused[/var/lib/postgresql]", "Disk used on the data volume", "%",
                  MONDAY, HOUR, values, season=168)


def _office_hours(hour: int) -> float:
    """0 at night, a bump between 07:00 and 19:00 that peaks at 13:00."""
    return max(0.0, math.sin(math.pi * (hour - 7) / 12)) if 7 <= hour <= 19 else 0.0


def mail_queue(weeks: int = 6, seed: int = 2) -> Series:
    """Messages waiting on mail-ex-01, one point per hour: about 20 at night, about 200 at 13:00."""
    rng = random.Random(seed)
    values = [float(max(0, round((20 + 180 * _office_hours(t % 24)) * rng.gauss(1, 0.08) + rng.gauss(0, 3))))
              for t in range(weeks * 168)]
    return Series("mail-ex-01", "mail.queue.size", "Mail queue", "messages", MONDAY, HOUR, values, season=24)


def response_time(weeks: int = 6, seed: int = 3) -> Series:
    """Response time of web-portal-01 in seconds, one point per hour: slower in office hours, noisy upwards."""
    rng = random.Random(seed)
    values = [round((0.6 + 0.25 * _office_hours(t % 24)) * math.exp(rng.gauss(0, 0.12)), 3)
              for t in range(weeks * 168)]
    return Series("web-portal-01", "web.response.time", "Response time", "s", MONDAY, HOUR, values, season=24)


def worker_count(weeks: int = 6, seed: int = 4) -> Series:
    """Worker processes of the payroll application on app-payroll-01, one point per hour.

    8 at night, 10 between 08:00 and 18:00, and one more on about 15 % of the hours. A metric that
    moves in steps: more than half of its points repeat the value of the day before.
    """
    rng = random.Random(seed)
    values = [float(8 + (2 if 8 <= t % 24 < 18 else 0) + (rng.random() < 0.15)) for t in range(weeks * 168)]
    return Series("app-payroll-01", "proc.num[payroll-worker]", "Payroll worker processes", "processes",
                  MONDAY, HOUR, values, season=24)


GENERATORS = {"disk_used": disk_used, "mail_queue": mail_queue, "response_time": response_time}
STEPPED = {"worker_count": worker_count}  # kept apart: its noise is a step, so its anomalies are sized in steps


def spread(series: Series) -> float:
    """Robust size of the ordinary noise: 1.4826 times the MAD of the change from one season to the next."""
    v, s = series.values, series.season
    changes = [v[i] - v[i - s] for i in range(s, len(v))]
    middle = statistics.median(changes)
    return 1.4826 * statistics.median(abs(c - middle) for c in changes) / math.sqrt(2)


def spike(series: Series, at: int, size: float, length: int = 1) -> tuple[Series, Anomaly]:
    """Add size to length points starting at index at."""
    values = list(series.values)
    for i in range(at, at + length):
        values[i] += size
    return replace(series, values=values), Anomaly("spike", at, at + length)


def level_shift(series: Series, at: int, size: float, length: int) -> tuple[Series, Anomaly]:
    """The level moves by size for length points, then comes back."""
    shifted, label = spike(series, at, size, length)
    return shifted, replace(label, kind="level_shift")


def slow_drift(series: Series, at: int, length: int, total: float) -> tuple[Series, Anomaly]:
    """A ramp that reaches total after length points, then the series is back to normal."""
    values = list(series.values)
    for i in range(length):
        values[at + i] += total * (i + 1) / length
    return replace(series, values=values), Anomaly("slow_drift", at, at + length)


def flat_line(series: Series, at: int, length: int) -> tuple[Series, Anomaly]:
    """The value stays stuck at what it was at index at, the way a dead collector repeats its last reading."""
    values = list(series.values)
    for i in range(at, at + length):
        values[i] = values[at]
    return replace(series, values=values), Anomaly("flat_line", at, at + length)


def with_anomalies(series: Series, first: int, gap: int, noise: float | None = None) -> tuple[Series, list[Anomaly]]:
    """One anomaly of each kind, sized from the ordinary noise of the series, at first, first + gap, ...

    Sizes: a spike of 8 times the noise on one point, a level shift of 6 times for two days of hourly
    points, a drift that reaches 10 times after four days, a flat line of two days.
    noise is given for a series that moves in steps, where the measured spread is 0.
    """
    noise = spread(series) if noise is None else noise
    out, labels = series, []
    for step, inject in enumerate([
        lambda s, at: spike(s, at, 8 * noise),
        lambda s, at: level_shift(s, at, 6 * noise, 48),
        lambda s, at: slow_drift(s, at, 96, 10 * noise),
        lambda s, at: flat_line(s, at, 48),
    ]):
        out, label = inject(out, first + step * gap)
        labels.append(label)
    return out, labels


def resample(points: list[tuple[int, float]], step: int) -> tuple[int, list[float], int]:
    """Put irregular (clock, value) points on a regular step. Returns (start, values, buckets filled).

    Each bucket holds the mean of its points. An empty bucket repeats the one before it, and the third
    value says how many were filled that way, because a detector must know what was never measured.
    """
    if not points:
        return 0, [], 0
    points = sorted(points)
    start = points[0][0] - points[0][0] % step
    buckets: dict[int, list[float]] = {}
    for clock, value in points:
        buckets.setdefault((clock - start) // step, []).append(value)
    values, filled = [], 0
    for i in range(max(buckets) + 1):
        if i in buckets:
            values.append(sum(buckets[i]) / len(buckets[i]))
        else:
            values.append(values[-1])
            filled += 1
    return start, values, filled
