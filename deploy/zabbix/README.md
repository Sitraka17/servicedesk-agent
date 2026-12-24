# Demo against a real Zabbix

I did not want to claim "works with Zabbix" after testing against a fake only. This folder starts a real Zabbix (official images, 8.0 LTS) on your machine, creates one host per server of the CMDB, raises problems on them and lets the sync turn them into incidents. You need Docker and about 1 GB of disk. Everything listens on 127.0.0.1 only. Run the commands from the repository root.

```bash
docker compose -f deploy/zabbix/docker-compose.yml up -d    # PostgreSQL, Zabbix server, web frontend
eval "$(uv run python -m deploy.zabbix.seed)"               # waits for the API, creates hosts, checks and a token

# An ordinary morning
rm -f snow.db                                               # start from the seed data, the numbers below assume it
uv run python -m deploy.zabbix.fire                         # 4 problems on 3 servers, 2 on the same one
uv run python -m zabbix_mcp.sync --dry-run                  # what would happen, nothing is written
uv run python -m zabbix_mcp.sync                            # incidents created or updated, problems acknowledged
uv run python -m zabbix_mcp.sync                            # again: 0 problems in, nothing to do
sqlite3 -header -column snow.db "SELECT host, name, severity, status, incident FROM alerts"
uv run python -m deploy.zabbix.fire --resolve               # everything back to normal
uv run python -m zabbix_mcp.sync                            # the 4 checks are marked cleared, with a note on their incident

# The storm
rm -f snow.db                                               # seed data again
uv run python -m deploy.zabbix.fire --storm                 # db-prod-01 goes down: 12 problems on 5 servers
uv run python -m zabbix_mcp.sync --no-fold --dry-run        # one incident per server, to compare: 5 incidents touched
uv run python -m zabbix_mcp.sync                            # ONE incident on db-prod-01, the 12 problems acknowledged
uv run python -m zabbix_mcp.sync                            # again: 0 problems in
sqlite3 snow.db "SELECT short_description || char(10) || description FROM incidents WHERE number = 'INC0010009'"
uv run python -m deploy.zabbix.fire --resolve
uv run python -m zabbix_mcp.sync                            # 12 checks cleared, nothing is closed

docker compose -f deploy/zabbix/docker-compose.yml down -v  # stop and delete the Zabbix data
```

What I measured on Zabbix 8.0.1 (the full console output is in [demo-output.txt](demo-output.txt), the same session on 7.0.33 in [demo-output-7.0.txt](demo-output-7.0.txt)). With the images already pulled, `up -d` returns after 7 seconds, the API answers 9 seconds later and the seed is finished 33 seconds after the start. The captured session (the commands above, plus a `docker compose ps`, a few more `sqlite3` queries to show the result and one more sync after each `--resolve`) took 48 seconds.

- The ordinary morning: 4 problems in, 2 incidents created, 1 existing incident updated, 0 folded, 4 of 4 problems acknowledged in Zabbix with their incident number. The second run finds 0 problems. After `--resolve` the sync reports "4 checks cleared" and the run after that has nothing to do.
- The storm without folding (dry run): 12 problems in, 1 incident would be created and 4 existing ones updated, so 5 incidents for one cause.
- The storm with folding, which is the default: 12 problems in, 1 incident created on db-prod-01 (priority 1, DBA-Team), 10 problems folded as symptoms on 4 servers, 12 of 12 acknowledged in one call. The second run finds 0 problems. After `--resolve`: 12 checks cleared, the incident stays open with the notes, closing it is a human decision.

The folding is a dependency rule read from the CMDB, not a diagnosis, and the incident text says so.

Things I checked on the real server and that the capture does not show:

- If you take more than about four and a half minutes, the numbers grow by one. The official image comes with a host called "Zabbix server" that expects an agent, and no agent runs in this demo. After about four and a half minutes (I read 4 min 43 s after the start on 8.0.1 and about 4 min 30 s on 7.0.33, by hand, and kept no capture of it) it raises "Linux: Zabbix agent is not available (for 3m)". That host is not in the CMDB, so the sync opens nothing, does not acknowledge it, and reports it on every run: "1 problems in, ... 1 on hosts missing from the CMDB". `fire.py` counts it apart: "(1 other open problems that do not belong to the demo are not listed.)". Both lines are what the code prints in that case, neither is in the two captures, which end before. I left it in, it is the CMDB gap rule on a real case.
- Suppressed problems. I suppressed one problem by hand and put a host in maintenance. `problem.get` without the `suppressed` parameter returns everything, with `"suppressed": "1"` on those; `suppressed: false` leaves them out. The sync leaves them alone and does not mark their checks cleared. Once the suppression ended, the next run took them (that last step on 8.0.1 only).
- A trigger on two hosts (8.0.1 only, no capture kept). The client asks `event.get` for the hosts of a problem, keeps them all in `hosts` and takes the one with the lowest host id as `host`, so the server an incident lands on does not depend on the order of the answer. The fake answers that way since this check, and `test_a_problem_on_several_hosts_keeps_them_all_in_a_stable_order` in `tests/test_zabbix_client.py` pins it.
- A problem that somebody acknowledged by hand before the first run still gets its incident, and the sync adds the incident number as a message only (action 4). Zabbix also accepts a plain acknowledge (action 6) on such a problem and records it as a message, on both versions.
- `problem.get`, `event.get` and `event.acknowledge` refuse a parameter they do not know (`Invalid parameter "/": unexpected parameter "selectHosts".`), so the host of a problem has to come from `event.get`. `host.get` ignores an unknown parameter.
- The four tools of `zabbix_mcp/server.py` answer the same through a spawned stdio MCP server process as in the tests.
- The one difference I found between the versions: 7.0.33 refuses `apiinfo.version` when a token comes with it (`The "apiinfo.version" method must be called without authorization header.`), 8.0.1 answers. Both refuse `user.login` with a token. The client sends neither with one. Event ids and the order of the problems inside the same second differ from run to run, the numbers above do not.

- `seed.py` logs in with the default account of the official image (`Admin`, override with `ZABBIX_USER` and `ZABBIX_PASSWORD`), so use it on a local demo only. It prints `export ZABBIX_URL=...` and `export ZABBIX_TOKEN=...` and writes the token nowhere. You can run it again: it creates only what is missing and issues a new token, valid for 7 days.
- `fire.py` speaks the Zabbix sender protocol in about 20 lines of Python, no `zabbix_sender` needed. Each check is a trapper item that holds 0 or 1, with a trigger on it. The list is in `checks.py`.
- The web interface is on http://127.0.0.1:8080 if you want to see the problems and the acknowledgements (Monitoring, Problems).
- `ZABBIX_TAG=alpine-7.0-latest` in front of the `docker compose` commands gives Zabbix 7.0 LTS. I ran the demo on 7.0.33 and 8.0.1 with the same numbers, both captures are in this folder.
- One thing I learned on the way: Zabbix 8.0 accepts trapper values from the server itself only, unless the item says otherwise. Behind Docker the values arrive from the bridge address, so the seed sets "Allowed hosts" on its items. It opens them to any sender only when `ZABBIX_URL` is on this machine. For any other Zabbix it stops and asks for `ZABBIX_TRAPPER_HOSTS`.
