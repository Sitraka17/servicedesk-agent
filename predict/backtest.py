"""Rolling-origin evaluation of every installed forecaster and of the two detectors, on the fictional series.

  python -m predict.backtest                         # every forecaster that can run here
  python -m predict.backtest --forecaster linear seasonal_trend
  python -m predict.backtest --no-write              # print only, write no file

A run is written to predict/results/latest.md. A run without the open-weights model never replaces
a latest.md that has the rows of the model: it is written to predict/results/latest-builtin.md.
python -m predict.readme copies the tables of both files into README.md.

Rolling origin means: stop the history at a point, forecast what comes next, compare with what the
series really did, move the point one day forward, and do it again. Nothing is fitted on the future.

Four tables:
  1. Accuracy over 48 hours: MAE, MASE (the MAE divided by the error that seasonal naive made inside
     the history, so below 1 is better than repeating the last season), coverage of the 0.1 to 0.9
     band (80 % would be honest), and the run time of one forecast.
  2. Time until the disk of db-prod-01 reaches 95 %, against when the series really got there:
     absolute and signed error, and the intervals that are closed apart from the open-ended ones.
  3. The detectors on one injected anomaly of each kind per series.
  4. The detectors on a metric that moves in steps, clean and with the same four kinds of anomaly.

The series are invented (predict/series.py), so these numbers compare methods with each other on
known shapes. They say nothing about a real server.
"""

import argparse
import os
import platform
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone

from . import detect, forecasters, openweights, series
from .predict import time_to_threshold

HERE = os.path.dirname(os.path.abspath(__file__))
FIRST_ORIGIN = 4 * 168       # four weeks of hourly history before the first forecast
EVERY = 24                   # one origin per day
HORIZON = 48                 # hours ahead, table 1
DISK_LIMIT = 95.0            # %
DISK_HORIZON = 14 * 24       # hours ahead, table 2
# series name -> (first index a detector is scored on, index of the first anomaly, gap to the next)
DETECTION = {"disk_used": (672, 760, 220), "mail_queue": (336, 400, 150), "response_time": (336, 400, 150)}
STEPPED = ("worker_count", 336, 400, 150)   # the same three numbers for the series that moves in steps
STEP_NOISE = 0.5                             # its anomalies are sized from half a step: a spike of 4 processes


def hardware() -> str:
    """The machine a run was measured on: chip, cores and memory, from the system itself."""
    chip = platform.processor() or platform.machine()
    if platform.system() == "Darwin":
        try:
            chip = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                                  timeout=5).stdout.strip() or chip
        except (OSError, subprocess.SubprocessError):
            pass
    try:
        memory = f", {os.sysconf('SC_PHYS_PAGES') * os.sysconf('SC_PAGE_SIZE') / 2 ** 30:.0f} GB of memory"
    except (ValueError, OSError, AttributeError):
        memory = ""
    return f"{chip}, {os.cpu_count()} cores{memory}"


def model_lines(names) -> list[str]:
    """What the row "chronos" really is: model, licence, device, and how long the model took to load."""
    if forecasters.MODEL not in names:
        return ["No open-weights model in this run, only the built-in forecasters."]
    name = openweights.model_name()
    start = time.perf_counter()
    openweights.load(name)
    seconds = time.perf_counter() - start
    return [f"The row \"{forecasters.MODEL}\" is the open-weights model {name}, licence {openweights.licence(name)}, "
            f"on the device \"{openweights.device()}\", zero-shot: nothing was trained or tuned on these series. "
            f"Importing the package and loading the model took {seconds:.1f} s in this run (longer the first time, when the weights are downloaded). "
            "That time is not in the ms column."]


def mean(numbers) -> float | None:
    numbers = list(numbers)
    return sum(numbers) / len(numbers) if numbers else None


def accuracy(s: series.Series, forecaster) -> dict:
    """MAE, MASE, coverage and run time over every origin of one series."""
    errors, scaled, inside, total, seconds = [], [], 0, 0, []
    for origin in range(FIRST_ORIGIN, len(s) - HORIZON + 1, EVERY):
        history, actual = s.values[:origin], s.values[origin:origin + HORIZON]
        start = time.perf_counter()
        f = forecaster(history, HORIZON, s.season)
        seconds.append(time.perf_counter() - start)
        mae = mean(abs(a - m) for a, m in zip(actual, f.median))
        naive = mean(abs(history[i] - history[i - s.season]) for i in range(s.season, origin))
        errors.append(mae)
        if naive:  # a flat or exactly periodic history gives no scale: the origin keeps its MAE and has no MASE
            scaled.append(mae / naive)
        inside += sum(lo <= a <= hi for a, lo, hi in zip(actual, f.lower, f.upper))
        total += HORIZON
    return {"origins": len(errors), "mae": mean(errors), "mase": mean(scaled), "coverage": inside / total,
            "ms": 1000 * statistics.median(seconds)}


def threshold_times(s: series.Series, forecaster) -> dict:
    """Predicted hours until DISK_LIMIT against the real ones, at every origin before the series gets there."""
    reached = next(i for i, v in enumerate(s.values) if v >= DISK_LIMIT)
    due = answered = hit = open_ended = quiet = false_alarms = 0
    errors = []
    for origin in range(FIRST_ORIGIN, reached, EVERY):
        truth = float(reached - (origin - 1))  # hours from the last known point, the step is one hour
        c = time_to_threshold(s.values[:origin], s.step, DISK_LIMIT, forecaster, DISK_HORIZON, s.season)
        if truth > DISK_HORIZON:
            quiet += 1
            false_alarms += c.within_horizon
            continue
        due += 1
        if c.within_horizon:
            answered += 1
            errors.append(c.median_hours - truth)  # positive: the answer is later than the truth, the risky side
            # An interval with no latest time inside the horizon is open-ended: it contains any later
            # time, so it is counted apart and never as a hit.
            if c.latest_hours is None:
                open_ended += 1
            else:
                hit += c.earliest_hours <= truth <= c.latest_hours
    return {"due": due, "answered": answered, "mae_hours": mean(abs(e) for e in errors),
            "signed_hours": mean(errors), "in_interval": hit, "open_ended": open_ended,
            "quiet": quiet, "false_alarms": false_alarms}


def detection(detectors: dict) -> dict:
    """Every detector on the three series with one injected anomaly of each kind. Counts are summed."""
    out = {}
    for name, run in detectors.items():
        reported = true_points = caught = anomalies = 0
        kinds = []
        for series_name, (start, first, gap) in DETECTION.items():
            s, labels = series.with_anomalies(series.GENERATORS[series_name](), first, gap)
            result = detect.score(run(s.values, s.season, start), labels, start)
            reported += result["reported"]
            true_points += result["true_points"]
            caught += result["caught"]
            anomalies += result["anomalies"]
            kinds += result["caught_kinds"]
        out[name] = {"reported": reported, "precision": true_points / reported if reported else None,
                     "caught": caught, "anomalies": anomalies,
                     "by_kind": {k: kinds.count(k) for k in ("spike", "level_shift", "slow_drift", "flat_line")}}
    return out


def stepped(detectors: dict) -> dict:
    """Every detector on the series that moves in steps: clean first, then with four anomalies sized in steps."""
    name, start, first, gap = STEPPED
    clean = series.STEPPED[name]()
    s, labels = series.with_anomalies(clean, first, gap, STEP_NOISE)
    out = {}
    for detector, run in detectors.items():
        result = detect.score(run(s.values, s.season, start), labels, start)
        out[detector] = {"judged": len(clean) - start, "clean": len(run(clean.values, clean.season, start)),
                         "reported": result["reported"], "precision": result["precision"],
                         "caught": result["caught"], "anomalies": result["anomalies"],
                         "kinds": ", ".join(k.replace("_", " ") for k in result["caught_kinds"]) or "none"}
    return out


def spike_facts() -> dict | None:
    """The spike injected on the mail queue next to the noise of its hour, measured here and not assumed."""
    start, first, gap = DETECTION["mail_queue"]
    clean = series.mail_queue()
    s, _ = series.with_anomalies(clean, first, gap)
    found = [f for f in detect.seasonal_mad(s.values[:first + 1], s.season, first, threshold=1.0) if f.index == first]
    if not found:
        return None
    hour = statistics.stdev(clean.values[first % clean.season::clean.season])
    return {"size": s.values[first] - clean.values[first], "hour": first % 24, "hour_sd": hour,
            "distance": (found[0].value - found[0].expected) / (found[0].upper - found[0].expected)}


def run(names: list[str]) -> dict:
    chosen = {name: forecasters.get(name) for name in names}
    data = {name: make() for name, make in series.GENERATORS.items()}
    detectors = {"seasonal_mad (no forecaster)": lambda v, season, start: detect.seasonal_mad(v, season, start)}
    for name, f in chosen.items():
        detectors[f"outside the band of {name}"] = (
            lambda v, season, start, f=f: detect.outside_forecast(v, season, f, start))
    return {
        "model": model_lines(names),
        "accuracy": {(s, name): accuracy(data[s], f) for s in data for name, f in chosen.items()},
        "threshold": {name: threshold_times(data["disk_used"], f) for name, f in chosen.items()},
        "detection": detection(detectors),
        "stepped": stepped(detectors),
        "spike": spike_facts(),
    }


def fmt(x, digits: int = 2) -> str:
    return "-" if x is None else f"{x:.{digits}f}"


def render(results: dict, command: str) -> str:
    extra = ", ".join(f"{k} {v}" for k, v in openweights.versions().items()) or "none installed"
    lines = [
        "# Backtest of the forecasters and detectors",
        "",
        f"Command: `{command}`",
        f"Run on {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC, Python {platform.python_version()}, "
        f"{platform.system()} {platform.machine()}. Optional forecasting packages: {extra}.",
        f"Hardware: {hardware()}.",
        *results.get("model", []),
        "The series are fictional and seeded (predict/series.py). Only the run times change from one run to the next.",
        "",
        f"## 1. Accuracy {HORIZON} hours ahead, one origin per day after four weeks of history",
        "",
        "| Series | Forecaster | Origins | MAE | MASE | Coverage of the 0.1 to 0.9 band | ms per forecast |",
        "|---|---|---|---|---|---|---|",
    ]
    for (s, name), r in results["accuracy"].items():
        lines.append(f"| {s} | {name} | {r['origins']} | {fmt(r['mae'], 3)} | {fmt(r['mase'])} | "
                     f"{100 * r['coverage']:.0f} % | {fmt(r['ms'], 1)} |")
    lines += [
        "",
        f"## 2. Hours until the disk of db-prod-01 reaches {DISK_LIMIT:g} %, horizon {DISK_HORIZON} hours",
        "",
        "\"Due\" origins are the days when the series really got there within the horizon. \"Quiet\" origins are "
        "the days when it did not, where an answer is a false alarm.",
        "",
        "The signed error is the answer minus the real time: positive means the forecaster says later than "
        "what happened. An open-ended interval has no latest time inside the horizon, so it contains any later "
        "time: it is counted apart and never as \"inside\".",
        "",
        "| Forecaster | Due origins | Answered | Mean absolute error (hours) | Mean signed error (hours) "
        "| Real time inside a closed interval | Open-ended intervals | Quiet origins | False alarms |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, r in results["threshold"].items():
        signed = "-" if r["signed_hours"] is None else f"{r['signed_hours']:+.1f}"
        lines.append(f"| {name} | {r['due']} | {r['answered']} | {fmt(r['mae_hours'], 1)} | {signed} | "
                     f"{r['in_interval']} | {r['open_ended']} | {r['quiet']} | {r['false_alarms']} |")
    spike = results.get("spike")
    about_spike = "" if not spike else (
        f" The spike on the mail queue is {spike['size']:.0f} messages at {spike['hour']}:00, a busy hour: "
        f"{spike['size'] / spike['hour_sd']:.1f} times the standard deviation of the clean series at that hour "
        f"({spike['hour_sd']:.1f} messages), and {spike['distance']:.2f} robust standard deviations from the expected "
        f"value for the default rule, which needs {detect.THRESHOLD:g}.")
    lines += [
        "",
        "## 3. Detection of 12 injected anomalies (3 series, 4 kinds)",
        "",
        "Precision is the share of reported points that are inside an injected anomaly. An anomaly is caught "
        "when at least one of its points is reported. A point reported just after an anomaly ended, while the "
        "expected level settles again, counts as wrong. Sizes are multiples of the overall noise of each series, "
        "not of the noise of the hour they fall on." + about_spike,
        "",
        "| Detector | Points reported | Precision | Caught | Spikes | Level shifts | Slow drifts | Flat lines |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, r in results["detection"].items():
        k = r["by_kind"]
        lines.append(f"| {name} | {r['reported']} | {fmt(r['precision'])} | {r['caught']}/{r['anomalies']} | "
                     f"{k['spike']}/3 | {k['level_shift']}/3 | {k['slow_drift']}/3 | {k['flat_line']}/3 |")
    if results.get("stepped"):
        judged = next(iter(results["stepped"].values()))["judged"]
        lines += [
            "",
            "## 4. A metric that moves in steps: the worker processes of app-payroll-01",
            "",
            f"Whole numbers, the same value most of the time. First the clean series, where every reported point is "
            f"a false alarm ({judged} points judged). Then the same series with four anomalies sized in steps: a spike "
            f"of {8 * STEP_NOISE:g} processes, a level shift of {6 * STEP_NOISE:g} for two days, a drift that reaches "
            f"{10 * STEP_NOISE:g} after four days, and a flat line of two days, which on this series changes almost nothing.",
            "",
            "| Detector | Reported on the clean series | Reported with the anomalies | Precision | Caught | Kinds caught |",
            "|---|---|---|---|---|---|",
        ]
        for name, r in results["stepped"].items():
            lines.append(f"| {name} | {r['clean']} | {r['reported']} | {fmt(r['precision'])} | "
                         f"{r['caught']}/{r['anomalies']} | {r['kinds']} |")
    return "\n".join(lines) + "\n"


def has_model_rows(path: str) -> bool:
    try:
        with open(path) as f:
            return f"| {forecasters.MODEL} |" in f.read()
    except OSError:
        return False


def target(names: list[str]) -> str:
    """Where a run is written. A run without the model never replaces a latest.md that has its rows."""
    latest = os.path.join(HERE, "results", "latest.md")
    if forecasters.MODEL in names or not has_model_rows(latest):
        return latest
    return os.path.join(HERE, "results", "latest-builtin.md")


def main():
    parser = argparse.ArgumentParser(description="Backtest the forecasters and detectors on the fictional series.")
    parser.add_argument("--forecaster", nargs="*", metavar="NAME",
                        help=f"forecasters to run, default every one that can run here: {', '.join(forecasters.names())}")
    parser.add_argument("--no-write", action="store_true", help="print only, write no file under predict/results/")
    args = parser.parse_args()
    names = args.forecaster or forecasters.names()
    try:
        results = run(names)
    except (ValueError, openweights.MissingExtra) as exc:
        raise SystemExit(str(exc))
    report = render(results, "uv run python -m predict.backtest" + "".join(" " + a for a in sys.argv[1:]))
    print(report)
    if not args.no_write:
        path = target(names)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(report)
        print(f"Written to {os.path.relpath(path)}." + ("" if path.endswith("latest.md") else
              " latest.md has the rows of the open-weights model and this run does not, so it was left alone."))


if __name__ == "__main__":
    main()
