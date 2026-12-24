"""Turn monitoring alerts (Prometheus Alertmanager, Zabbix) into incidents, grouping duplicates.

Rules, in this order, for each server (CI) in a batch:
  1. Host not in the CMDB: no incident, the alert is reported as unmatched (that is a CMDB gap).
  2. The CI already has an open incident: add a work note to it, never a second incident.
  3. Otherwise: open one incident for all the new alerts of that CI.
  4. Folding, before 2 and 3: when an alerting server is the one that at least two other alerting
     servers depend on in the CMDB (cmdb_rel, directly or through another server), their new alerts
     go to ONE incident on that server, the probable root cause. Its own alerts come first, the
     symptoms are listed by server, the priority is the highest severity of the lot (an alert on a
     server that is not production counts as 3 at most). If an open incident on the root already
     tracks alerts, that one is updated. If not, a new one is opened even when a person has another
     ticket open on the root, which is named in the text and left alone.
     Servers that do not depend on the root keep rules 2 and 3. See probable_roots for the edge cases.
     A prediction (source "prediction", from predict/zabbix.py) follows rules 2 and 3 too, but a real alert
     never joins an incident that a prediction opened: it gets its own, with its own priority, and the
     text names the prediction incident. A person's ticket that got the note of a prediction is an
     ordinary ticket.
  5. A resolved alert adds a note to its incident. Closing the incident stays a human decision, also
     when the root's own alert clears while symptoms still fire. Cleared symptoms get one note per
     batch on the root incident, not one per alert. An incident that a person resolved already gets
     no note, the alert is only marked resolved.
An alert that keeps firing only bumps its counter, so a flapping check does not flood the ticket.
A check that cleared and fires again goes back to the incident that tracked it, while that one is open.

Folding looks at the alerts of the batch and at the checks of earlier batches that still fire on an
open incident. So symptoms that come one sync after the root join its incident. The webhook delivers
one alert per call: the root's alert opens an ordinary incident, the first symptom server still gets
its own (one server is below the threshold), and from the second symptom server on the alerts join the
root's incident. Incidents that are open already are never merged or moved.

So the result depends on the order of arrival, and I left it that way. Root and symptoms in one batch:
a new incident, and a person's ticket on the root is left alone. Root alone first: rule 2 notes its
alert on the person's ticket, that ticket now tracks the root, and the symptoms that come later are
written on it (its priority is raised, its title is not changed). Moving the root's alert to a new
incident afterwards would break "never moved" and the number already written back to the monitoring.

  python -m servicenow_mcp.alerts samples/alertmanager_firing.json
  python -m servicenow_mcp.alerts samples/zabbix_problem.json --source zabbix
  python -m servicenow_mcp.alerts --serve 8085      # POST /alertmanager and /zabbix
  python -m servicenow_mcp.alerts FILE --no-fold    # rule 4 off, one incident per server, to compare
"""

import argparse
import json
import re
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import server, store

# Priority 1 critical ... 4 low, same scale as incidents.
PROMETHEUS_SEVERITY = {"critical": 1, "page": 1, "high": 2, "major": 2, "warning": 3, "minor": 3, "info": 4, "none": 4}
PREDICTION = "prediction"  # source of predict/zabbix.py. A forecast is not an alert: it never counts for folding.
ZABBIX_SEVERITY = {"disaster": 1, "high": 2, "average": 3, "warning": 4, "information": 4, "not classified": 4}


@dataclass
class Alert:
    source: str
    key: str          # stable id of the check, so the same alert is recognised when it fires again
    host: str
    name: str
    severity: int
    firing: bool
    summary: str
    time: str


def parse_alertmanager(payload: dict) -> list[Alert]:
    """Alertmanager webhook, format version 4."""
    alerts = []
    for a in payload.get("alerts", []):
        labels, notes = a.get("labels", {}), a.get("annotations", {})
        host = labels.get("instance") or labels.get("host") or labels.get("node") or ""
        name = labels.get("alertname", "unnamed alert")
        alerts.append(Alert(
            source="prometheus",
            key=a.get("fingerprint") or f"prometheus:{name}:{host}",
            host=host,
            name=name,
            severity=PROMETHEUS_SEVERITY.get(labels.get("severity", "").lower(), 3),
            firing=a.get("status", payload.get("status")) == "firing",
            summary=notes.get("summary") or notes.get("description") or name,
            time=a.get("startsAt", "")[:16].replace("T", " "),
        ))
    return alerts


def parse_zabbix(payload: dict) -> list[Alert]:
    """Zabbix webhook media type. Expected fields, filled with Zabbix macros:
    trigger_id {TRIGGER.ID}, host {HOST.HOST}, trigger {EVENT.NAME}, severity {EVENT.SEVERITY},
    event_value {EVENT.VALUE} (1 problem, 0 recovery), time {EVENT.DATE} {EVENT.TIME}.
    A list of such objects is accepted too."""
    events = payload if isinstance(payload, list) else [payload]
    alerts = []
    for e in events:
        host = e.get("host", "")
        alerts.append(Alert(
            source="zabbix",
            key=f"zabbix:{e.get('trigger_id') or e.get('trigger')}:{host}",
            host=host,
            name=e.get("trigger", "Zabbix problem"),
            severity=ZABBIX_SEVERITY.get(str(e.get("severity", "")).lower(), 3),
            firing=str(e.get("event_value", "1")) == "1",
            summary=e.get("trigger", "Zabbix problem"),
            time=str(e.get("time", "")),
        ))
    return alerts


def ci_for_host(host: str, conn) -> tuple[str, str] | None:
    """Map 'db-prod-03:9100' or 'DB-PROD-03.example.com' to the CMDB name and environment."""
    name = re.split(r"[:.]", host.strip().lower())[0]
    row = conn.execute("SELECT name, environment FROM cmdb_ci WHERE LOWER(name) = ?", (name,)).fetchone()
    return (row["name"], row["environment"]) if row else None


def opened_by_prediction(conn) -> set[str]:
    """The incidents that a prediction opened: the monitoring is the caller and every alert they track is a prediction.

    A person's ticket that only got the note of a prediction is not one of them.
    """
    return {r[0] for r in conn.execute(
        "SELECT i.number FROM incidents i JOIN alerts a ON a.incident = i.number WHERE i.caller = 'monitoring'"
        " GROUP BY i.number HAVING SUM(a.source != ?) = 0", (PREDICTION,))}


def open_incident_on(ci: str, conn, skip: set[str] = frozenset()) -> str | None:
    states = ",".join("?" * len(store.OPEN_STATES))
    rows = conn.execute(
        f"SELECT number FROM incidents WHERE ci = ? AND state IN ({states}) ORDER BY priority, number",
        (ci, *store.OPEN_STATES),
    )
    return next((r["number"] for r in rows if r["number"] not in skip), None)


# A server is only named as the probable root cause when at least this many other servers that
# depend on it are alerting too. With one, "A needs B and both alert" is too thin to hide A's ticket.
FOLD_MIN_SYMPTOM_HOSTS = 2


def probable_roots(firing: set[str], depends_on: dict[str, set[str]]) -> dict[str, list[str]]:
    """Pick the probable root causes among the servers that are alerting. Returns {root: [symptom servers]}.

    firing is the set of CIs with a firing alert, depends_on is {child: {parents}} from the CMDB.
    A root is an alerting server that depends on no other alerting server. Every other alerting server
    goes to the root it depends on, directly or through other servers (alerting or not). So in a chain
    database <- mail server <- relay where all three alert, the database is the root of both.
    A server that depends on two alerting parents goes to their common alerting ancestor when there is
    one, because that ancestor is then the only root above it. When the two parents are independent
    roots, it goes to the nearest one (fewest hops), and on equal distance to the name that sorts first:
    that tie-break is arbitrary, it only keeps the result stable.
    A root is kept only with at least FOLD_MIN_SYMPTOM_HOSTS symptom servers. Two servers is a
    coincidence as often as a cause, and below the threshold everybody keeps their own incident.
    Servers in a dependency cycle with no alerting server above them have no root and are left alone.
    This is a rule on the dependency table, not a diagnosis: it says where to look first.
    """
    above = {ci: {a: hops for a, hops in store.ancestors(ci, depends_on).items() if a in firing} for ci in firing}
    tops = {ci for ci in firing if not above[ci]}
    groups: dict[str, list[str]] = {}
    for ci in sorted(firing - tops):
        candidates = sorted((hops, root) for root, hops in above[ci].items() if root in tops)
        if candidates:
            groups.setdefault(candidates[0][1], []).append(ci)
    return {root: hosts for root, hosts in sorted(groups.items()) if len(hosts) >= FOLD_MIN_SYMPTOM_HOSTS}


def _capped(severity: int, environment: str) -> int:
    """A test box going down is not a P1: an alert on a server that is not production counts as 3 at most."""
    return severity if environment == "production" else max(severity, 3)


def _n(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def _line(a: Alert) -> str:
    return f"- [{a.source}] {a.name}" + (f": {a.summary}" if a.summary != a.name else "") + (f" ({a.time})" if a.time else "")


def storm_text(root: str, own: list[Alert], symptoms: dict[str, list[Alert]], also_open: list[str] = (),
               earlier_on: str = "this incident already") -> str:
    """Text of the folded incident: the root's own alerts first, then the symptoms grouped by server.

    earlier_on says where the root's earlier alerts are when it has no new one.
    """
    count, others = len(own) + sum(len(batch) for batch in symptoms.values()), len(symptoms)
    by_severity = lambda a: (a.severity, a.name)  # noqa: E731
    if own:
        where = (f"{_n(count, 'new alert')} on {_n(others + 1, 'server')}, and the {_n(others, 'other server')} "
                 f"depend{'s' if others == 1 else ''} on {root}")
    else:  # the root alerted earlier: every server counted here is a symptom server
        where = f"{_n(count, 'new alert')} on {_n(others, 'server')} that depend{'s' if others == 1 else ''} on {root}"
    lines = [
        f"Probable root cause: {root}. {where} in the CMDB, directly or through another server. "
        f"This comes from a dependency rule, not from a diagnosis: check {root} first.",
        f"Alerts on {root}:",
        *([_line(a) for a in sorted(own, key=by_severity)] or [f"- none new, the earlier ones are on {earlier_on}"]),
        f"Symptoms on the servers that depend on {root}:",
    ]
    for host in sorted(symptoms):
        lines.append(f"{host}:")
        lines += [_line(a) for a in sorted(symptoms[host], key=by_severity)]
    if also_open:
        lines.append(f"Already open on {root} and left as it is: {'; '.join(also_open)}.")
    return "\n".join(lines)


def alert_incident_on(ci: str, conn, skip: set[str] = frozenset()) -> str | None:
    """The open incident on this server that already tracks alerts, if any.

    An incident on another server that holds an alert of this one (folded there as a symptom) does not count.
    skip is for the incidents a prediction opened, which a real alert must not join.
    """
    states = ",".join("?" * len(store.OPEN_STATES))
    rows = conn.execute(
        f"SELECT i.number FROM incidents i JOIN alerts a ON a.incident = i.number WHERE i.ci = ?"
        f" AND i.state IN ({states}) ORDER BY (a.ci = i.ci AND a.status = 'firing') DESC, a.status = 'firing' DESC,"
        f" i.priority, i.number",
        (ci, *store.OPEN_STATES),
    )
    return next((r["number"] for r in rows if r["number"] not in skip), None)


def _track(alerts: list[tuple[str, Alert]], number: str):
    """Remember which incident each alert went to, so repeats, acknowledgements and recoveries find it."""
    with store.connect() as conn:
        for ci, a in alerts:
            conn.execute(
                "INSERT INTO alerts (alert_key, source, host, ci, name, severity, status, incident, first_seen, last_seen)"
                " VALUES (?,?,?,?,?,?,'firing',?,?,?) ON CONFLICT(alert_key) DO UPDATE SET"
                " status='firing', incident=excluded.incident, last_seen=excluded.last_seen,"
                " occurrences=occurrences+1",
                (a.key, a.source, a.host, ci, a.name, a.severity, number, store.now(), store.now()),
            )


def _fold(root: str, own: list[Alert], symptoms: dict[str, list[Alert]]) -> dict:
    """One incident on the root for its own new alerts and the new alerts of the servers that depend on it."""
    everything = own + [a for batch in symptoms.values() for a in batch]
    new = [(root, a) for a in own] + [(host, a) for host, batch in symptoms.items() for a in batch]
    states = ",".join("?" * len(store.OPEN_STATES))
    with store.connect() as conn:
        env_of = {r["name"]: r["environment"] for r in conn.execute("SELECT name, environment FROM cmdb_ci")}
        existing = alert_incident_on(root, conn, opened_by_prediction(conn))  # a storm never joins a forecast
        also_open = [f"{r['number']} ({r['short_description']})" for r in conn.execute(
            f"SELECT number, short_description FROM incidents WHERE ci = ? AND state IN ({states}) ORDER BY number",
            (root, *store.OPEN_STATES)) if r["number"] != existing]
        # The storm is the new alerts and the ones that already fire: on the incident it joins, or on the
        # root when its earlier alerts are tracked by the incident of another server.
        earlier = [dict(r) for r in conn.execute(
            f"SELECT a.ci, a.name, a.severity, a.incident FROM alerts a JOIN incidents i ON i.number = a.incident"
            f" WHERE a.status = 'firing' AND a.source != ? AND i.state IN ({states})"
            f" AND {'a.incident' if existing else 'a.ci'} = ? ORDER BY a.severity, a.name",
            (PREDICTION, *store.OPEN_STATES, existing or root))]
    # Capped alert by alert: a production symptom keeps its severity when the root is a test box.
    priority = min([_capped(a.severity, env_of[ci]) for ci, a in new]
                   + [_capped(e["severity"], env_of.get(e["ci"], "production")) for e in earlier])
    if existing:
        text = storm_text(root, own, symptoms, also_open)
        current = server.get_incident(existing)["priority"]
        server.update_incident(existing, work_note=text, priority=priority if priority < current else 0)
        number, verb = existing, "noted"
    else:
        if own:
            worst = min(own, key=lambda a: a.severity).summary
            title = f"{worst} (probable root cause, {len(everything)} alerts on {len(symptoms) + 1} servers)"
        else:  # the root's earlier alerts sit on the incident of another server, where it was a symptom
            worst = earlier[0]["name"] if earlier else min(everything, key=lambda a: a.severity).summary
            title = (f"{worst} (probable root cause, {_n(len(everything), 'new alert')} on "
                     f"{_n(len(symptoms), 'server')} that depend on {root})")
        text = storm_text(root, own, symptoms, also_open,
                          ", ".join(sorted({e["incident"] for e in earlier})) or "no open incident")
        created = server.create_incident(title, ci=root, priority=priority, caller="monitoring",
                                         description=text, different_problem=True)
        number, verb = created["created"], "created"
    _track(new, number)
    return {"action": verb, "ci": root, "incident": number, "alerts": [a.name for a in own],
            "probable_root_cause": True, "folded": len(everything) - len(own),
            "symptoms": {host: [a.name for a in batch] for host, batch in sorted(symptoms.items())}}


def ingest(alerts: list[Alert], fold: bool = True) -> list[dict]:
    """Apply the rules and return what was done, one line per action.

    fold=False switches rule 4 off: one incident per server, as before the dependency table existed.
    """
    actions = []
    by_ci: dict[str, list[Alert]] = {}
    with store.connect() as conn:
        known = {r["alert_key"]: dict(r) for r in conn.execute("SELECT * FROM alerts")}
        env_of = {}
        for a in alerts:
            match = ci_for_host(a.host, conn)
            if match is None:
                actions.append({"action": "unmatched", "host": a.host, "alert": a.name,
                                "detail": "host not in the CMDB, no incident opened"})
                continue
            ci, env_of[ci] = match
            by_ci.setdefault(ci, []).append(a)
        still_open = {r[0] for r in conn.execute(
            f"SELECT number FROM incidents WHERE state IN ({','.join('?' * len(store.OPEN_STATES))})",
            store.OPEN_STATES)}
        depends_on = store.relations(conn) if fold else {}

    new_of: dict[str, list[Alert]] = {}
    resolved: list[tuple[str, Alert]] = []
    firing_now = set()
    for ci, batch in by_ci.items():
        # The same check can appear twice in one payload: keep its last state only.
        latest = {a.key: a for a in batch}
        firing = [a for a in latest.values() if a.firing]
        resolved += [(ci, a) for a in latest.values() if not a.firing]
        repeats = [a for a in firing if a.key in known and known[a.key]["status"] == "firing"
                   and known[a.key]["incident"] in still_open]
        new_of[ci] = [a for a in firing if a not in repeats]
        if any(a.source != PREDICTION for a in firing):
            firing_now.add(ci)
        with store.connect() as conn:
            for a in repeats:
                conn.execute("UPDATE alerts SET occurrences = occurrences + 1, last_seen = ? WHERE alert_key = ?",
                             (store.now(), a.key))
                actions.append({"action": "repeat", "ci": ci, "alert": a.name,
                                "incident": known[a.key]["incident"], "detail": "still firing, counter bumped"})

    # A check of an earlier batch that still fires on an open incident counts too, so symptoms that
    # arrive after the root (next sync, next webhook call) still find it.
    cleared_keys = {a.key for _ci, a in resolved}
    firing_now |= {k["ci"] for k in known.values() if k["status"] == "firing" and k["incident"] in still_open
                   and k["alert_key"] not in cleared_keys and k["source"] != PREDICTION}
    for root, hosts in probable_roots(firing_now, depends_on).items():
        symptoms = {host: new_of.pop(host) for host in hosts if new_of.get(host)}
        if symptoms:  # nothing new below the root: the root follows the ordinary rules
            actions.append(_fold(root, new_of.pop(root, []), symptoms))

    for ci, new in new_of.items():
        if not new:
            continue
        # A check that fires again goes back to the incident that tracked it. Then the incident on this
        # server that tracks alerts already, and only then the oldest open ticket on it.
        tracked = [known[a.key]["incident"] for a in new if a.key in known and known[a.key]["incident"] in still_open]
        real = any(a.source != PREDICTION for a in new)
        with store.connect() as conn:
            # A forecast is not an outage: a real alert never lands on the incident that a prediction opened.
            forecasts = opened_by_prediction(conn) if real else set()
            existing = ((tracked[0] if tracked else None) or alert_incident_on(ci, conn, forecasts)
                        or open_incident_on(ci, conn, forecasts))
            beside = sorted(forecasts & still_open & {r[0] for r in conn.execute(
                "SELECT number FROM incidents WHERE ci = ?", (ci,))}) if not existing else []
        lines = "; ".join(f"[{a.source}] {a.name}: {a.summary} ({a.time})" for a in new)
        if existing:
            server.update_incident(existing, work_note=f"New alerts on {ci}: {lines}")
            number, verb = existing, "noted"
        else:
            priority = _capped(min(a.severity for a in new), env_of[ci])
            worst = min(new, key=lambda a: a.severity)
            title = worst.summary + (f" (+{len(new) - 1} other alerts)" if len(new) > 2 else
                                     " (+1 other alert)" if len(new) == 2 else "")
            if beside:
                lines += f". Also open on {ci}, opened by a prediction and left as it is: {', '.join(beside)}"
            created = server.create_incident(title, ci=ci, priority=priority, caller="monitoring",
                                             description=lines, different_problem=bool(beside))
            number, verb = created["created"], "created"
        _track([(ci, a) for a in new], number)
        actions.append({"action": verb, "ci": ci, "incident": number, "alerts": [a.name for a in new]})

    return actions + _clear(resolved, known)


def _firing_on(incident: str, conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT ci, name FROM alerts WHERE incident = ? AND status = 'firing'",
                                          (incident,))]


CLOSED_ALREADY = "incident already resolved, no note added"


def _clear(resolved: list[tuple[str, Alert]], known: dict) -> list[dict]:
    """Rule 5: a note for each cleared alert of the incident's own server, one note in all for the symptoms."""
    actions = []
    with store.connect() as conn:
        incidents = [dict(r) for r in conn.execute("SELECT number, ci, state FROM incidents")]
        ci_of = {r["number"]: r["ci"] for r in incidents}
        # A person resolved these already: the alert is marked resolved, the incident gets no note.
        closed = {r["number"] for r in incidents if r["state"] not in store.OPEN_STATES}
        conn.executemany("UPDATE alerts SET status = 'resolved', last_seen = ? WHERE alert_key = ?",
                         [(store.now(), a.key) for ci, a in resolved
                          if ci_of.get(known.get(a.key, {}).get("incident"), ci) != ci])
    symptoms_of: dict[str, dict[str, list[str]]] = {}
    said_done = set()
    for ci, a in resolved:
        incident = known.get(a.key, {}).get("incident")
        if incident and ci_of.get(incident, ci) != ci:  # a symptom on the incident of another server
            symptoms_of.setdefault(incident, {}).setdefault(ci, []).append(a.name)
            continue
        with store.connect() as conn:
            conn.execute("UPDATE alerts SET status = 'resolved', last_seen = ? WHERE alert_key = ?",
                         (store.now(), a.key))
            still = _firing_on(incident, conn) if incident else []
        if incident in closed:
            actions.append({"action": "cleared", "ci": ci, "alert": a.name, "incident": incident,
                            "detail": CLOSED_ALREADY})
            continue
        if incident:
            note = f"Alert cleared: {a.name} on {ci}."
            if not still:
                note += " No alert is firing on this incident anymore, it can probably be resolved."
                said_done.add(incident)
            elif all(s["ci"] != ci for s in still):
                hosts = sorted({s["ci"] for s in still})
                note += (f" Nothing is firing on {ci} itself anymore, but {len(still)} symptom alert(s) on "
                         f"{', '.join(hosts)} still are. I resolve nothing automatically: check them before closing.")
            server.update_incident(incident, work_note=note)
        actions.append({"action": "cleared", "ci": ci, "alert": a.name, "incident": incident,
                        "detail": "all alerts cleared" if incident and not still else ""})
    for incident, by_host in symptoms_of.items():
        if incident in closed:
            actions += [{"action": "cleared", "ci": host, "alert": name, "incident": incident, "symptom": True,
                         "detail": CLOSED_ALREADY} for host, names in sorted(by_host.items()) for name in names]
            continue
        with store.connect() as conn:
            still = _firing_on(incident, conn)
        count = sum(len(names) for names in by_host.values())
        detail = "; ".join(host + ": " + ", ".join(names) for host, names in sorted(by_host.items()))
        note = f"Symptoms cleared: {count} alert(s) on {len(by_host)} server(s) ({detail}). "
        if still:
            note += f"{len(still)} alert(s) still firing on this incident."
        elif incident not in said_done:
            note += "No alert is firing on this incident anymore, it can probably be resolved."
        server.update_incident(incident, work_note=note.strip())
        actions += [{"action": "cleared", "ci": host, "alert": name, "incident": incident, "symptom": True,
                     "detail": "" if still else "all alerts cleared"}
                    for host, names in sorted(by_host.items()) for name in names]
    return actions


PARSERS = {"alertmanager": parse_alertmanager, "prometheus": parse_alertmanager, "zabbix": parse_zabbix}


def serve(port: int, fold: bool = True):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            source = self.path.strip("/").split("/")[0]
            if source not in PARSERS:
                self.send_error(404, "POST to /alertmanager or /zabbix")
                return
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            try:
                result = ingest(PARSERS[source](json.loads(body)), fold)
            except (ValueError, KeyError) as exc:
                self.send_error(400, f"bad payload: {exc}")
                return
            out = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    print(f"Listening on http://127.0.0.1:{port}/alertmanager and /zabbix")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


def main():
    parser = argparse.ArgumentParser(description="Turn monitoring alerts into incidents.")
    parser.add_argument("file", nargs="?", help="JSON payload to ingest")
    parser.add_argument("--source", choices=sorted(PARSERS), default="alertmanager")
    parser.add_argument("--serve", type=int, metavar="PORT", help="run a webhook receiver instead")
    parser.add_argument("--no-fold", action="store_true",
                        help="do not fold symptoms on a probable root cause: one incident per server")
    args = parser.parse_args()
    if args.serve:
        serve(args.serve, not args.no_fold)
        return
    if not args.file:
        parser.error("give a JSON file or --serve PORT")
    with open(args.file) as f:
        for action in ingest(PARSERS[args.source](json.load(f)), not args.no_fold):
            print(json.dumps(action))


if __name__ == "__main__":
    main()
