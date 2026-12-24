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
item.get and history.get, added for predict/zabbix.py, were compared with a real Zabbix 8.0.1 only:
- history.get reads one table per value type and the default is the unsigned one, so a float item asked
  without "history": 0 returns an empty list and no error. It refuses a parameter it does not know and a
  sortfield other than itemid, clock or ns. Everything comes back as strings, a float as its short form
  ("64.4", not "64.4000"). time_till includes its second.
- item.get ignores a parameter it does not know, like host.get. The fake refuses it, for the same reason
  as above. It refuses to sort by value_type ('Sorting by field "value_type" not allowed.'); name and key_ work.
- A value sent to the trapper port without "ns" gets one from the server, counting up inside a request.
  The fake counts up per item.
item.create and the trapper port (start_trapper) are there for deploy/zabbix/metrics.py: the server takes
values with a "clock" in the past and answers with the counters of the sender protocol. A value for an
item it does not know counts as failed.
One thing the real server does and the fake does not: asked to acknowledge (action 6) a problem that is
acknowledged already, both versions record the message only (action 4) and return the event id.
"""

import json
import socket
import socketserver
import struct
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
    "item.get": {"hostids", "filter", "output", "sortfield", "limit"},
    "item.create": {"hostid", "name", "key_", "type", "value_type", "units", "history", "trapper_hosts", "delay",
                    "params"},
    "history.get": {"output", "history", "itemids", "time_from", "time_till", "sortfield", "sortorder", "limit"},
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
        self.items: dict[str, dict] = {}                         # itemid -> item
        self.history: dict[str, list[tuple[int, int, float]]] = {}  # itemid -> (clock, ns, value)
        self.calls: list[str] = []
        self.authorizations: list[tuple[str, str]] = []  # (method, Authorization header) of every call
        self.http_status = 200      # set to 500 to simulate a broken frontend
        self.raw_body = None        # set to bytes to answer something that is not JSON
        self._next_id = 100
        self._httpd = None
        self._trapper = None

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

    def add_item(self, host: str, key: str, name: str = "", value_type: str = "0", units: str = "") -> str:
        """value_type "0" is a float item, "3" an unsigned one, "4" text. The host is created when it is new."""
        if host not in self.hosts:
            self.add_host(host)
        itemid = self._id()
        self.items[itemid] = {"itemid": itemid, "hostid": self.hosts[host]["hostid"], "name": name or key,
                              "key_": key, "value_type": value_type, "units": units}
        self.history[itemid] = []
        return itemid

    def add_history(self, itemid: str, points):
        """points: (clock, value) pairs, in any order."""
        rows = self.history[itemid]
        for clock, value in points:
            rows.append((int(clock), len(rows), value))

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

    def _item_get(self, p: dict) -> list[dict]:
        rows = [i for i in self.items.values() if "hostids" not in p or i["hostid"] in [str(h) for h in p["hostids"]]]
        for field, wanted in (p.get("filter") or {}).items():
            wanted = [str(w) for w in (wanted if isinstance(wanted, list) else [wanted])]
            rows = [i for i in rows if str(i.get(field)) in wanted]
        if p.get("sortfield"):
            if p["sortfield"] not in ("itemid", "name", "key_", "delay", "history", "trends", "type", "status"):
                raise ApiError(APPLICATION, f'Sorting by field "{p["sortfield"]}" not allowed.')
            rows = sorted(rows, key=lambda i: i.get(p["sortfield"], ""))
        if p.get("limit"):
            rows = rows[:int(p["limit"])]
        fields = p.get("output", "extend")
        return [{k: v for k, v in i.items() if fields == "extend" or k in fields or k == "itemid"} for i in rows]

    def _history_get(self, p: dict) -> list[dict]:
        """Like the real one, it reads one table per value type and the default is 3, the unsigned one."""
        table = str(p.get("history", 3))
        if p.get("sortfield", "clock") not in ("itemid", "clock", "ns"):
            raise ApiError(INVALID_PARAMS, 'Invalid parameter "/sortfield/1": value must be one of "itemid", "clock", "ns".')
        ids = [str(i) for i in (p["itemids"] if isinstance(p.get("itemids"), list) else [p.get("itemids")])]
        rows = [(itemid, clock, ns, value) for itemid in ids if self.items.get(itemid, {}).get("value_type") == table
                for clock, ns, value in self.history[itemid]
                if clock >= int(p.get("time_from", 0)) and ("time_till" not in p or clock <= int(p["time_till"]))]
        rows = sorted(rows, key=lambda r: (r[1], r[2]), reverse=p.get("sortorder") == "DESC")
        if p.get("limit"):
            rows = rows[:int(p["limit"])]
        return [{"itemid": itemid, "clock": str(clock), "value": f"{value:.15g}" if table == "0" else str(int(value)),
                 "ns": str(ns)} for itemid, clock, ns, value in rows]

    def _item_create(self, p: dict) -> dict:
        host = next((h for h in self.hosts.values() if h["hostid"] == str(p.get("hostid"))), None)
        if host is None:
            raise ApiError(APPLICATION, "No permissions to referred object or it does not exist!")
        itemid = self.add_item(host["host"], p["key_"], p.get("name", ""), str(p.get("value_type", 3)), p.get("units", ""))
        self.items[itemid].update({k: str(p[k]) for k in ("type", "history", "trapper_hosts") if k in p})
        return {"itemids": [itemid]}

    def take_values(self, request: dict) -> dict:
        """What the trapper port does with one "sender data" request: store what it knows, count the rest as failed."""
        by_key = {(h["host"], i["key_"]): i["itemid"] for i in self.items.values()
                  for h in self.hosts.values() if h["hostid"] == i["hostid"]}
        processed = failed = 0
        for value in request.get("data", []):
            itemid = by_key.get((value.get("host"), value.get("key")))
            if itemid is None:
                failed += 1
                continue
            self.add_history(itemid, [(value.get("clock", 1798081920), float(value["value"]))])
            processed += 1
        return {"response": "success", "info": f"processed: {processed}; failed: {failed}; "
                                               f"total: {processed + failed}; seconds spent: 0.000100"}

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
                   "host.get": self._host_get, "event.acknowledge": self._event_acknowledge,
                   "item.get": self._item_get, "history.get": self._history_get,
                   "item.create": self._item_create}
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

    def start_trapper(self) -> int:
        """The trapper port: the Zabbix sender protocol on a free localhost port. Returns the port."""
        fake = self

        class Trapper(socketserver.BaseRequestHandler):
            def handle(self):
                _magic, _flags, length, _reserved = struct.unpack("<4sBII", self.request.recv(13, socket.MSG_WAITALL))
                answer = json.dumps(fake.take_values(json.loads(self.request.recv(length, socket.MSG_WAITALL)))).encode()
                self.request.sendall(b"ZBXD\x01" + struct.pack("<II", len(answer), 0) + answer)

        self._trapper = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Trapper)
        threading.Thread(target=self._trapper.serve_forever, daemon=True).start()
        return self._trapper.server_address[1]

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        if self._trapper:
            self._trapper.shutdown()
            self._trapper.server_close()
