"""Read the history of chosen items from a real Zabbix, look for anomalies, predict a threshold crossing.

  python -m predict.zabbix --item db-prod-01 'vfs.fs.pused[/]' --threshold 95
  python -m predict.zabbix --item mail-ex-01 mail.queue.size --season-hours 24 --forecaster seasonal_naive
  python -m predict.zabbix --item db-prod-01 'vfs.fs.pfree[/]' --threshold 5 --below --open

Needs ZABBIX_URL and ZABBIX_TOKEN, like the sync. It only reads from Zabbix (host.get, item.get,
history.get). By default it prints and writes nothing anywhere.

The numbers come from plain code: the robust rule of detect.py for the anomalies, and the forecaster
you pick for the time to the threshold (PREDICT_FORECASTER or --forecaster, seasonal_trend by
default, "chronos" for the open-weights model). No chat model reads the series.

With --open, a predicted crossing goes through the rules of servicenow_mcp/alerts.py under the source
name "prediction":
- no open incident on the server: one incident is opened, priority 3 when the earliest time of the
  interval is less than 24 hours away, priority 4 otherwise. Never higher: a forecast is not an outage.
- an open incident on the server: a work note on it, its priority is left alone.
- a second run with the same prediction still standing changes nothing but a counter.
- a later run where the earliest time has come under 24 hours ("more urgent"): a note with the new
  sentence, and priority 3 on the incident when the prediction opened it and it was at 4. On a
  person's ticket only the note. The priority is never lowered again by a later run.
- a later run that no longer predicts the crossing adds a note saying so. Nothing is closed.
- a value that is past the threshold already opens nothing: that is a problem for a Zabbix trigger.
  When a prediction was standing, it ends there ("reached") with a note that says so.
- a person resolved the incident that the prediction opened: the prediction stays quiet ("quiet")
  until it has cleared once. A scheduled run does not reopen what an operator closed.
Nothing is acknowledged in Zabbix, because there is no Zabbix problem yet. Anomalies are printed
only, they never open anything. A prediction never counts as an alert for the folding rule, and a
real alert never joins the incident that a prediction opened: it gets its own.

Limits I know about:
- The history is put on a regular step (one hour by default) by averaging, and a hole repeats the
  value before it. The output says how many steps were filled that way.
- "Now" is the last value Zabbix has. If the item stopped reporting, the forecast starts in the past.
- One call of history.get returns 50000 values at most and the newest are kept. Past that the output
  says that the history was cut and where it starts.
- "quiet" is decided on the incident that the prediction opened. A prediction noted on a person's
  ticket that is resolved later opens a new incident on the next run, as before.

What is verified and what is not:
- Verified offline: the whole path against the in-process fake Zabbix (tests/test_predict_zabbix.py).
- Verified on a real Zabbix 8.0.1: three items with weeks of history sent by deploy/zabbix/metrics.py,
  read back through item.get and history.get, the detection, the time to the threshold, --open and a
  second --open that opens nothing more. The console output is in deploy/zabbix/demo-output-predict.txt.
- Verified offline only, not on a real Zabbix: "more urgent", "reached", "quiet", and the note of a
  history cut at the limit of one call (tested with a limit of 500 on the fake).
- Not verified: Zabbix 7.0, and an item fed by an agent at an irregular pace.
"""

import argparse
import json
from datetime import datetime, timezone

from servicenow_mcp import alerts, server, store
from zabbix_mcp import client

from . import detect, forecasters, openweights, series
from .predict import time_to_threshold

SOURCE = alerts.PREDICTION
URGENT_HOURS = 24  # an earliest time under this gives priority 3, otherwise 4
MAX_DAYS = 365
MAX_HORIZON_HOURS = 24 * 90


def stamp(clock: int) -> str:
    return datetime.fromtimestamp(clock, timezone.utc).strftime("%Y-%m-%d %H:%M")


def analyse(host: str, key: str, threshold: float | None = None, below: bool = False, days: int = 14,
            step: int = 3600, season_hours: int = 24, horizon_hours: int = 168, forecaster: str | None = None,
            recent_hours: int = 24, now: int | None = None) -> dict:
    """Pull one item and return plain numbers: the anomalies of the last hours, and the time to the threshold.

    now is the end of the period in epoch seconds, the present by default.
    Raises ZabbixError when Zabbix cannot be read or the item is unknown or not numeric, and ValueError
    when a size is out of bounds: the caller can be a chat model, and a horizon is a list in memory.
    """
    if not 1 <= days <= MAX_DAYS:
        raise ValueError(f"days must be between 1 and {MAX_DAYS}.")
    if not 1 <= horizon_hours <= MAX_HORIZON_HOURS:
        raise ValueError(f"horizon_hours must be between 1 and {MAX_HORIZON_HOURS} (90 days).")
    if season_hours < 1 or step < 1:
        raise ValueError("season_hours and step must be at least 1.")
    item = client.get_item(host, key)
    if item is None:
        raise client.ZabbixError(f"Host {host} has no item with the key {key!r}.")
    end = int(now if now is not None else datetime.now(timezone.utc).timestamp())
    points = client.history(item, end - days * 86400, end, limit=client.HISTORY_LIMIT)
    start, values, filled = series.resample(points, step)
    season = max(1, season_hours * 3600 // step)
    out = {
        "host": host, "key": key, "name": item["name"], "unit": item["units"],
        "values_read": len(points), "points": len(values), "step_seconds": step, "steps_filled": filled,
        "from": stamp(start) if values else None, "to": stamp(start + (len(values) - 1) * step) if values else None,
        "last_value": round(values[-1], 4) if values else None, "season_points": season,
        "anomalies": [], "prediction": None, "notes": [],
    }
    if len(points) >= client.HISTORY_LIMIT:
        out["notes"].append(f"Zabbix returned {len(points)} values, the limit of one call, so the history was cut to the "
                            f"newest ones: it starts at {out['from']} UTC and not {days} days back. Ask for fewer days.")
    if len(values) < 2 * season:
        out["notes"].append(f"Only {len(values)} points, less than two seasons of {season}: no detection, no prediction.")
        return out

    recent = max(0, len(values) - recent_hours * 3600 // step)
    if len(values) < 4 * season + 3:
        out["notes"].append(f"Less than about four seasons of {season} points: the detection rule cannot judge "
                            "the recent points yet. Read more days of history.")
    out["detector"] = "seasonal_mad"
    for f in detect.detect(values, season, recent):
        out["anomalies"].append({"time": stamp(start + f.index * step), **{k: v for k, v in f.as_dict().items() if k != "index"}})

    if threshold is not None:
        crossing = time_to_threshold(values, step, threshold, forecasters.get(forecaster), horizon_hours * 3600 // step,
                                     season, direction="below" if below else "above")
        out["prediction"] = {**crossing.as_dict(), "text": crossing.text(f"{item['name']} on {host}", item["units"])}
    return out


def alert_key(host: str, key: str) -> str:
    return f"{SOURCE}:{key}:{host}"


def to_alert(result: dict) -> alerts.Alert | None:
    """The alert a prediction becomes: firing when the crossing is within the horizon, a recovery when not.

    None without a threshold, and when the value is at the threshold already: that is for a Zabbix
    trigger, not a forecast. "Already" is read before rounding, so a crossing in two minutes still fires.
    """
    p = result["prediction"]
    if p is None or p["reached"]:
        return None
    urgent = p["earliest_hours"] is not None and p["earliest_hours"] < URGENT_HOURS
    summary = (f"Prediction, not a problem in Zabbix yet. {p['text']} Computed from {result['points']} points "
               f"up to {result['to']} UTC.")
    return alerts.Alert(SOURCE, alert_key(result["host"], result["key"]), result["host"],
                        f"Predicted: {result['name']} reaches {p['threshold']:g} {result['unit']}".strip(),
                        3 if urgent else 4, p["within_horizon"], summary, result["to"])


def _reached(before: dict, text: str, still_open: bool) -> dict:
    """The value got to the threshold while a prediction was standing: the prediction ends, with a note."""
    with store.connect() as conn:
        conn.execute("UPDATE alerts SET status = 'resolved', last_seen = ? WHERE alert_key = ?",
                     (store.now(), before["alert_key"]))
    if still_open:
        server.update_incident(before["incident"], work_note=(
            f"{before['name']} on {before['ci']}: the threshold is reached. {text} The prediction ends here, "
            "this is now for the Zabbix trigger. Nothing was closed."))
    return {"action": "reached", "ci": before["ci"], "alert": before["name"], "incident": before["incident"],
            "detail": "the threshold is reached, the prediction ends, this is now for the Zabbix trigger"}


def _more_urgent(alert: alerts.Alert, before: dict, own_incident: bool) -> dict:
    """The earliest time came under URGENT_HOURS on a later run. Only an incident the prediction opened is raised."""
    with store.connect() as conn:
        conn.execute("UPDATE alerts SET severity = ? WHERE alert_key = ?", (alert.severity, alert.key))
    raise_it = own_incident and server.get_incident(before["incident"])["priority"] > alert.severity
    server.update_incident(before["incident"], work_note=f"More urgent. {alert.summary}",
                           priority=alert.severity if raise_it else 0)
    detail = (f"earliest time under {URGENT_HOURS} h, priority raised to {alert.severity}" if raise_it else
              f"earliest time under {URGENT_HOURS} h, note added, priority left alone")
    return {"action": "more urgent", "ci": before["ci"], "alert": alert.name, "incident": before["incident"],
            "detail": detail}


def open_predictions(results: list[dict]) -> list[dict]:
    """Feed the predictions to the incident rules. A prediction that no longer holds clears only what it opened."""
    with store.connect() as conn:
        standing = {r["alert_key"]: dict(r) for r in conn.execute(
            "SELECT alert_key, ci, name, severity, incident FROM alerts WHERE source = ? AND status = 'firing'",
            (SOURCE,))}
        own = alerts.opened_by_prediction(conn)
        still_open = {r[0] for r in conn.execute(
            f"SELECT number FROM incidents WHERE state IN ({','.join('?' * len(store.OPEN_STATES))})",
            store.OPEN_STATES)}
    actions, batch = [], []
    for result in results:
        before = standing.get(alert_key(result["host"], result["key"]))
        alert = to_alert(result)
        if alert is None:
            if before and result["prediction"]:
                actions.append(_reached(before, result["prediction"]["text"], before["incident"] in still_open))
        elif not alert.firing:
            batch += [alert] if before else []
        elif before and before["incident"] in own - still_open:
            actions.append({"action": "quiet", "ci": before["ci"], "alert": alert.name, "incident": before["incident"],
                            "detail": "a person resolved the incident of this prediction, it stays quiet until it clears once"})
        else:
            if before and before["incident"] in still_open and alert.severity < before["severity"]:
                actions.append(_more_urgent(alert, before, before["incident"] in own))
            batch.append(alert)
    return actions + (alerts.ingest(batch, fold=False) if batch else [])


def render(result: dict) -> str:
    unit = f" {result['unit']}" if result["unit"] else ""
    if not result["points"]:
        return (f"{result['host']} {result['key']} ({result['name']}): Zabbix has no value for this item in the "
                "period asked. No detection, no prediction.")
    lines = [f"{result['host']} {result['key']} ({result['name']}): {result['points']} points of "
             f"{result['step_seconds']} s from {result['from']} to {result['to']} UTC, {result['steps_filled']} filled, "
             f"last value {result['last_value']}{unit}."]
    lines += result["notes"]
    for a in result["anomalies"]:
        lines.append(f"  anomaly {a['time']}: {a['value']}{unit}, expected {a['expected']} "
                     f"(band {a['lower']} to {a['upper']}), {abs(a['excess'])}{unit} {'above' if a['excess'] > 0 else 'below'} it.")
    if "detector" in result and not result["anomalies"] and not result["notes"]:
        lines.append("  no anomaly in the recent points (rule seasonal_mad).")
    if result["prediction"]:
        lines.append("  " + result["prediction"]["text"])
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description="Detection and prediction on the history of Zabbix items. Read-only unless --open.")
    parser.add_argument("--item", nargs=2, action="append", metavar=("HOST", "KEY"), required=True,
                        help="technical host name and item key, can be given several times")
    parser.add_argument("--threshold", type=float, help="predict when the value reaches this")
    parser.add_argument("--below", action="store_true", help="the threshold is reached from above (free space, for example)")
    parser.add_argument("--days", type=int, default=14, help="days of history to read, default 14")
    parser.add_argument("--step", type=int, default=3600, help="seconds between two points after resampling, default 3600")
    parser.add_argument("--season-hours", type=int, default=24, help="length of one season, default 24 (use 168 for a weekly pattern)")
    parser.add_argument("--horizon-hours", type=int, default=168, help="how far ahead to look, default 168")
    parser.add_argument("--forecaster", help=f"one of: {', '.join([*forecasters.BUILT_IN, forecasters.MODEL])}")
    parser.add_argument("--json", action="store_true", help="print one JSON object per item instead of text")
    parser.add_argument("--open", action="store_true",
                        help="turn a predicted crossing into a priority 3 or 4 incident, or a note on the open one")
    args = parser.parse_args()
    try:
        results = [analyse(host, key, args.threshold, args.below, args.days, args.step, args.season_hours,
                           args.horizon_hours, args.forecaster) for host, key in args.item]
    except (client.ZabbixError, ValueError, openweights.MissingExtra) as exc:
        raise SystemExit(str(exc))
    for result in results:
        print(json.dumps(result) if args.json else render(result))
    if not args.open:
        print("Nothing was written. Add --open to turn a predicted crossing into an incident or a note.")
        return
    actions = open_predictions(results)
    for action in actions:
        print(json.dumps(action))
    if not actions:
        past = any(r["prediction"] and r["prediction"]["reached"] for r in results)
        print("The value is at the threshold already, so nothing was opened: that is for a Zabbix trigger." if past
              else "No crossing is predicted within the horizon, so nothing was opened.")


if __name__ == "__main__":
    main()
