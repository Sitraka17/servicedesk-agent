"""In-process fake of the Zabbix JSON-RPC API, just the methods zabbix_mcp/client.py uses.

It answers on a free localhost port from a thread, keeps hosts and problems in memory, records every
acknowledgement and the Authorization header of every call, and refuses a missing or wrong token. Like the real API it returns every value as a string,
except the event ids in the answer of event.acknowledge, which are numbers.

The answers and the error codes and texts were compared with a real Zabbix 7.0.33 and 8.0.1 (see
deploy/zabbix), including the "suppressed" filter of problem.get (a manual suppression and a maintenance
period) and, on 8.0.1 only, a problem on a trigger that spans two hosts. 8.0 adds two fields to a problem,
cep_ruleid and flags, which nothing here reads.

Where the two versions differ, the fake takes the stricter one:
- 7.0.33 refuses apiinfo.version when an Authorization header comes with it, 8.0.1 answers. The fake refuses.
- problem.get, event.get and event.acknowledge refuse a parameter they do not know on both versions
  (host.get ignores it on both). The fake also refuses the real parameters it does not implement, so a
  test cannot pass on a filter that the fake would silently ignore.
One thing the real server does and the fake does not: asked to acknowledge (action 6) a problem that is
acknowledged already, both versions record the message only (action 4) and return the event id.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "fake-token-for-tests"

INVALID_PARAMS = (-32602, "Invalid params.")
NOT_FOUND = (-32601, "Method not found.")
APPLICATION = (-32500, "Application error.")

# The parameters the fake implements. Anything else is refused the way the real API refuses a parameter it does not know.
PARAMS = {
    "problem.get": {"output", "selectTags", "recent", "sortfield", "sortorder", "severities", "acknowledged",
                    "suppressed", "hostids", "eventids", "limit"},
    "event.get": {"eventids", "output", "selectHosts"},
    "event.acknowledge": {"eventids", "action", "message"},
}


class ApiError(Exception):
    def __init__(self, kind: tuple, data: str):
        super().__init__(data)
        self.code, self.message, self.data = *kind, data


class FakeZabbix:
    def __init__(self):
        self.hosts: dict[str, dict] = {}
        self.problems: list[dict] = []
        self.acknowledgements: list[dict] = []
        self.calls: list[str] = []
        self.authorizations: list[tuple[str, str]] = []  # (method, Authorization header) of every call
        self.http_status = 200      # set to 500 to simulate a broken frontend
        self.raw_body = None        # set to bytes to answer something that is not JSON
        self._next_id = 100
        self._httpd = None

    # test data

    def _id(self) -> str:
        self._next_id += 1
        return str(self._next_id)

    def add_host(self, name: str, groups=("Linux servers",), tags=(), status="0") -> str:
        hostid = self._id()
        self.hosts[name] = {
            "hostid": hostid, "host": name, "name": name, "status": status, "description": "",
            "maintenance_status": "0",
            "hostgroups": [{"groupid": str(i + 2), "name": g} for i, g in enumerate(groups)],
            "tags": [{"tag": t, "value": v} for t, v in tags],
        }
        return hostid

    def add_problem(self, host: str, name: str, severity: int = 3, clock: int = 1798081920,
                    acknowledged: bool = False, tags=(), trigger_id: str | None = None,
                    suppressed: bool = False, other_hosts=()) -> str:
        """clock 1798081920 is 2026-12-24 03:12:00 UTC. The host is created when it is new.

        trigger_id: give the one of an earlier problem to make the same check fire again.
        other_hosts: more hosts of the same trigger, as event.get lists them, in that order before the host.
        """
        for h in (*other_hosts, host):
            if h not in self.hosts:
                self.add_host(h)
        eventid = self._id()
        self.problems.append({
            "eventid": eventid, "source": "0", "object": "0", "objectid": trigger_id or self._id(),
            "clock": str(clock), "ns": "0", "r_eventid": "0", "r_clock": "0", "r_ns": "0",
            "cause_eventid": "0", "correlationid": "0", "userid": "0", "name": name,
            "acknowledged": "1" if acknowledged else "0", "severity": str(severity),
            "suppressed": "1" if suppressed else "0",
            "opdata": "", "urls": [], "_host": host, "_other_hosts": list(other_hosts),
            "tags": [{"tag": t, "value": v} for t, v in tags],
        })
        return eventid

    def resolve(self, eventid: str) -> str:
        """The check is fine again: the problem leaves the list (problem.get with recent false). Returns its trigger id."""
        gone = next(r for r in self.problems if r["eventid"] == str(eventid))
        self.problems.remove(gone)
        return gone["objectid"]

    # the API

    def _problem_get(self, p: dict) -> list[dict]:
        rows = self.problems
        if "severities" in p:
            wanted = p["severities"] if isinstance(p["severities"], list) else [p["severities"]]
            rows = [r for r in rows if int(r["severity"]) in [int(s) for s in wanted]]
        if "acknowledged" in p:
            rows = [r for r in rows if (r["acknowledged"] == "1") == bool(p["acknowledged"])]
        if "suppressed" in p:
            rows = [r for r in rows if (r["suppressed"] == "1") == bool(p["suppressed"])]
        if "hostids" in p:
            rows = [r for r in rows if self.hosts[r["_host"]]["hostid"] in [str(h) for h in p["hostids"]]]
        if "eventids" in p:
            rows = [r for r in rows if r["eventid"] in [str(e) for e in p["eventids"]]]
        rows = sorted(rows, key=lambda r: int(r["eventid"]), reverse=p.get("sortorder") == "DESC")
        if p.get("limit"):
            rows = rows[:int(p["limit"])]
        return [{k: v for k, v in r.items() if not k.startswith("_") and (k != "tags" or "selectTags" in p)}
                for r in rows]

    def _event_get(self, p: dict) -> list[dict]:
        ids = p["eventids"] if isinstance(p.get("eventids"), list) else [p.get("eventids")]
        out = []
        for r in self.problems:
            if r["eventid"] in [str(e) for e in ids]:
                event = {"eventid": r["eventid"]}
                if "selectHosts" in p:
                    event["hosts"] = [{"hostid": h["hostid"], "host": h["host"], "name": h["name"]}
                                      for h in (self.hosts[n] for n in (*r["_other_hosts"], r["_host"]))]
                out.append(event)
        return out

    def _host_get(self, p: dict) -> list[dict]:
        names = p.get("filter", {}).get("host", [])
        names = names if isinstance(names, list) else [names]
        out = []
        for name in names:
            if name in self.hosts:
                h = dict(self.hosts[name])
                if "selectHostGroups" not in p:
                    h.pop("hostgroups")
                if "selectTags" not in p:
                    h.pop("tags")
                out.append(h)
        return out

    def _event_acknowledge(self, p: dict):
        for required in ("eventids", "action"):
            if required not in p:
                raise ApiError(INVALID_PARAMS, f'Invalid parameter "/": the parameter "{required}" is missing.')
        ids = [str(e) for e in (p["eventids"] if isinstance(p["eventids"], list) else [p["eventids"]])]
        action = int(p["action"])
        if action & 4 and not p.get("message"):
            raise ApiError(INVALID_PARAMS, 'Incorrect value for field "message": cannot be empty.')
        known = {r["eventid"]: r for r in self.problems}
        for e in ids:
            if e not in known:
                raise ApiError(APPLICATION, "No permissions to referred object or it does not exist!")
        for e in ids:
            if action & 2:
                known[e]["acknowledged"] = "1"
            self.acknowledgements.append({"eventid": e, "action": action, "message": p.get("message", "")})
        return {"eventids": [int(e) for e in ids]}

    def handle(self, request: dict, authorization: str) -> dict:
        method, params = request.get("method", ""), request.get("params") or {}
        self.calls.append(method)
        self.authorizations.append((method, authorization))

        def error(kind: tuple, data: str) -> dict:
            return {"jsonrpc": "2.0", "error": {"code": kind[0], "message": kind[1], "data": data},
                    "id": request.get("id")}

        if method == "apiinfo.version":
            if authorization:
                return error(INVALID_PARAMS, 'The "apiinfo.version" method must be called without authorization header.')
            return {"jsonrpc": "2.0", "result": "7.0.33", "id": request.get("id")}
        if authorization != f"Bearer {TOKEN}":
            return error(INVALID_PARAMS, "Not authorized.")
        methods = {"problem.get": self._problem_get, "event.get": self._event_get,
                   "host.get": self._host_get, "event.acknowledge": self._event_acknowledge}
        if method not in methods:
            api = method.split(".")[0]
            known = api in {m.split(".")[0] for m in methods}
            return error(NOT_FOUND, f'Incorrect method "{method}".' if known else f'Incorrect API "{api}".')
        unknown = [k for k in params if k not in PARAMS.get(method, params)]
        if unknown:
            return error(INVALID_PARAMS, f'Invalid parameter "/": unexpected parameter "{unknown[0]}".')
        try:
            return {"jsonrpc": "2.0", "result": methods[method](params), "id": request.get("id")}
        except ApiError as exc:
            return error((exc.code, exc.message), exc.data)

    # the HTTP server

    def start(self) -> str:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if not self.path.endswith("/api_jsonrpc.php"):
                    self.send_error(404)
                    return
                if fake.http_status != 200:
                    self.send_error(fake.http_status)
                    return
                out = fake.raw_body if fake.raw_body is not None else json.dumps(
                    fake.handle(json.loads(body), self.headers.get("Authorization", ""))).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
