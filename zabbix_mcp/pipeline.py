"""Health of the alert to incident pipeline as one JSON document, for a monitoring system to poll.

  python -m zabbix_mcp.pipeline                          # print the document once
  python -m zabbix_mcp.pipeline --serve 127.0.0.1:9108   # GET /metrics.json

The sync (zabbix_mcp/sync.py) writes one row per real run into the table sync_runs of the incident
database, so the numbers survive a restart of this server and of the machine. Everything else is
counted from the incidents, the alerts and the CMDB at the moment of the request. Nothing is cached
and nothing is written by a request: the database is opened read-only. When the file is missing the
request fails with a sentence (a 500 over HTTP) and no database is created, so a wrong SNOW_DB cannot
pass for a pipeline with the seed data in it. A database that has no sync_runs table yet reads as
"no run recorded". No LLM.

What the document holds:
  sync       the last run: how long ago, how long it took, whether it failed and why, and the counts
             of the last run that succeeded (problems Zabbix listed, incidents created and updated,
             problems folded, acknowledged, left unacknowledged, on hosts missing from the CMDB).
  pipeline   what is tracked right now: Zabbix problems that still fire on an open incident, the
             number of incidents that carry them, and the fold ratio (problems per incident).
  incidents  the open incidents by priority and the age of the oldest one.
  roots      one entry per server that the folding rule can name as a probable root cause (at least
             FOLD_MIN_SYMPTOM_HOSTS servers depend on it in the CMDB), with its open incidents and the
             problems folded on it. Zabbix low-level discovery reads this list.

Conventions, so that a dependent item never becomes unsupported: every value is a number or a string,
never null. An age that does not exist yet (no successful run, no open incident) is -1. The fold
ratio is 0 when nothing is tracked.

The server has no authentication and only answers GET. A request that cannot be answered gets a 500
with the reason as JSON, and a locked database is given up after 2 seconds. It listens on 127.0.0.1 unless another address
is given, and the document holds server names from the CMDB, so think before opening it wider.
"""

import argparse
import json
import os
import pathlib
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from servicenow_mcp import alerts, store

PATH = "/metrics.json"
DEFAULT_BIND = "127.0.0.1:9108"
SCHEMA_VERSION = 1
KEEP_RUNS = 500         # rows kept in sync_runs, the oldest go first
ERROR_MAX_CHARS = 500   # an error message is cut there, a stack of them must not fill the table
READ_TIMEOUT = 2.0      # seconds a request waits for a locked database: under the 3 s of a Zabbix HTTP agent item
PRIORITIES = (1, 2, 3, 4)

RUNS_TABLE = """CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started REAL, duration REAL, ok INTEGER, error TEXT,
    problems_seen INTEGER, unacknowledged INTEGER, summary TEXT
)"""

# Keys of the summary of sync.run, under the names they have in the document.
COUNTS = {
    "problems_in": "problems_in",
    "incidents_created": "incidents_created",
    "incidents_updated": "incidents_updated",
    "problems_folded": "folded",
    "problems_acknowledged": "acknowledged",
    "acknowledgements_failed": "acknowledgements_failed",
    "problems_unmatched": "unmatched",
    "checks_cleared": "cleared",
}


def record_sync(started: float, duration: float, result: dict | None = None, error: str = ""):
    """Write one run of the sync. result is what sync.run returned, error the message when it raised.

    A run whose acknowledgements failed is recorded as failed, with its counts: the incidents are
    written, the monitoring does not know their numbers yet.
    """
    summary = (result or {}).get("summary", {})
    seen = (result or {}).get("zabbix", {})
    failed = summary.get("acknowledgements_failed", 0)
    if result is not None and failed and not error:
        first = next((a["error"] for a in result.get("acknowledgements", []) if a.get("error")), "")
        error = f"{failed} acknowledgements failed. {first}".strip()
    with store.connect() as conn:
        conn.execute(RUNS_TABLE)
        conn.execute(
            "INSERT INTO sync_runs (started, duration, ok, error, problems_seen, unacknowledged, summary)"
            " VALUES (?,?,?,?,?,?,?)",
            (float(started), float(duration), 0 if error else 1, error[:ERROR_MAX_CHARS],
             seen.get("problems_open", 0), seen.get("unacknowledged", 0), json.dumps(summary)))
        conn.execute("DELETE FROM sync_runs WHERE id <= (SELECT MAX(id) FROM sync_runs) - ?", (KEEP_RUNS,))


def _age(text: str | None, now: float) -> float:
    """Seconds since a date of the incident table ("2026-10-22" or "2026-10-22 14:05", UTC). -1 when unreadable."""
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            then = datetime.strptime(text or "", fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        return max(0.0, round(now - then.timestamp(), 1))
    return -1.0


@contextmanager
def read_only():
    """The incident database, opened so that nothing can be written. A missing file is an error, not a new database."""
    path = store.db_path()
    if not os.path.isfile(path):
        raise FileNotFoundError(f"no incident database at {path}")
    conn = sqlite3.connect(pathlib.Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=READ_TIMEOUT)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _has_table(conn, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _sync(conn, now: float) -> dict:
    def one(sql: str):
        # No table: the sync never ran on this database, which reads like an empty table.
        return conn.execute(sql).fetchone() if recorded else None

    recorded = _has_table(conn, "sync_runs")
    last = one("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1")
    good = one("SELECT * FROM sync_runs WHERE ok = 1 ORDER BY id DESC LIMIT 1")
    # A failed run still knows what it counted when only the acknowledgements failed.
    counted = last if last is not None and last["summary"] not in (None, "{}") else good
    summary = json.loads(counted["summary"] or "{}") if counted is not None else {}
    if not isinstance(summary, dict):
        summary = {}  # a row somebody wrote by hand: no counts, not a crash
    failures = one("SELECT COUNT(*) FROM sync_runs WHERE ok = 0"
                   " AND id > COALESCE((SELECT MAX(id) FROM sync_runs WHERE ok = 1), 0)")
    out = {
        "runs_recorded": one("SELECT COUNT(*) FROM sync_runs")[0] if recorded else 0,
        "last_run_age_seconds": max(0.0, round(now - last["started"], 1)) if last is not None else -1.0,
        "last_success_age_seconds": max(0.0, round(now - good["started"], 1)) if good is not None else -1.0,
        "last_duration_seconds": round(last["duration"], 3) if last is not None else 0.0,
        "last_error": 0 if last is None or last["ok"] else 1,
        "last_error_message": "" if last is None else last["error"] or "",
        "consecutive_failures": failures[0] if failures is not None else 0,
        "problems_seen": int(counted["problems_seen"] or 0) if counted is not None else 0,
        "problems_unacknowledged": int(counted["unacknowledged"] or 0) if counted is not None else 0,
    }
    out.update({name: int(summary.get(key) or 0) for name, key in COUNTS.items()})
    return out


def _tracked(conn) -> list[dict]:
    """The Zabbix problems that still fire on an open incident, with the server of that incident."""
    states = ",".join("?" * len(store.OPEN_STATES))
    return [dict(r) for r in conn.execute(
        f"SELECT a.ci, a.incident, i.ci AS incident_ci FROM alerts a JOIN incidents i ON i.number = a.incident"
        f" WHERE a.source = 'zabbix' AND a.status = 'firing' AND i.state IN ({states})", store.OPEN_STATES)]


def root_candidates(depends_on: dict[str, set[str]]) -> dict[str, int]:
    """The servers the folding rule can name as a root: {server: how many servers depend on it}.

    Directly or through another server, as in alerts.probable_roots, and with the same minimum.
    """
    dependents: dict[str, int] = {}
    for ci in depends_on:
        for ancestor in store.ancestors(ci, depends_on):
            dependents[ancestor] = dependents.get(ancestor, 0) + 1
    return {ci: n for ci, n in sorted(dependents.items()) if n >= alerts.FOLD_MIN_SYMPTOM_HOSTS}


def collect(now: float | None = None) -> dict:
    """The whole document. now is a Unix time, for the tests. Reads only, and raises when there is no database."""
    now = time.time() if now is None else now
    states = ",".join("?" * len(store.OPEN_STATES))
    with read_only() as conn:
        sync = _sync(conn, now)
        tracked = _tracked(conn)
        open_rows = [dict(r) for r in conn.execute(
            f"SELECT ci, priority, opened_at FROM incidents WHERE state IN ({states})", store.OPEN_STATES)]
        # A database made before the dependency table existed has no root cause candidate.
        candidates = root_candidates(store.relations(conn) if _has_table(conn, "cmdb_rel") else {})

    carrying = {t["incident"] for t in tracked}
    ages = [age for age in (_age(r["opened_at"], now) for r in open_rows) if age >= 0]
    incidents = {"open": len(open_rows)}
    incidents.update({f"p{p}": sum(1 for r in open_rows if r["priority"] == p) for p in PRIORITIES})
    incidents["oldest_open_age_seconds"] = max(ages) if ages else -1.0

    roots = [{
        "ci": ci,
        "dependents": dependents,
        "open_incidents": sum(1 for r in open_rows if r["ci"] == ci),
        "problems_own": sum(1 for t in tracked if t["incident_ci"] == ci and t["ci"] == ci),
        "problems_folded": sum(1 for t in tracked if t["incident_ci"] == ci and t["ci"] != ci),
    } for ci, dependents in candidates.items()]

    return {
        "schema": SCHEMA_VERSION,
        "generated_at": int(now),
        "sync": sync,
        "pipeline": {
            "problems_tracked": len(tracked),
            "incidents_tracking": len(carrying),
            "fold_ratio": round(len(tracked) / len(carrying), 2) if carrying else 0.0,
        },
        "incidents": incidents,
        "roots": roots,
    }


def parse_bind(text: str) -> tuple[str, int]:
    """"9108", ":9108" or "127.0.0.1:9108". A port alone listens on 127.0.0.1."""
    host, _, port = text.strip().rpartition(":")
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"{text!r} is not HOST:PORT")
    return host or "127.0.0.1", int(port)


def make_server(host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: dict):
            out = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(out)

        def do_GET(self):
            if self.path.split("?")[0] != PATH:
                self._send(404, {"error": f"GET {PATH}"})
                return
            try:
                self._send(200, collect())
            except (sqlite3.Error, OSError) as exc:
                self._send(500, {"error": f"cannot read the incident database: {exc}"})
            except Exception as exc:  # a row nobody expected: answer with the reason, never drop the connection
                self._send(500, {"error": f"cannot build the document: {type(exc).__name__}: {exc}"})

        def log_message(self, *args):
            pass  # one line per poll would bury everything else

    return ThreadingHTTPServer((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(
        description="Health of the alert to incident pipeline as JSON: printed once, or served over HTTP.")
    parser.add_argument("--serve", nargs="?", const=DEFAULT_BIND, metavar="HOST:PORT",
                        help=f"answer GET {PATH} until stopped, on {DEFAULT_BIND} when no address is given")
    args = parser.parse_args()
    if not args.serve:
        try:
            print(json.dumps(collect(), indent=2))
        except (sqlite3.Error, OSError) as exc:
            raise SystemExit(f"Cannot read the incident database: {exc}")
        return
    try:
        host, port = parse_bind(args.serve)
        httpd = make_server(host, port)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"Cannot listen on {args.serve}: {exc}")
    print(f"Listening on http://{host}:{port}{PATH} (database {store.db_path()})", file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
