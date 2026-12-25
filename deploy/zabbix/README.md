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

## Metrics with history: detection and prediction

The checks above hold 0 or 1. `predict/zabbix.py` needs numbers with a past, so `metrics.py` adds four numeric trapper items and fills them with the invented series of `predict/series.py`. Start from the Zabbix of the first block (`up -d` and the `eval` of the seed), then:

```bash
uv run python -m deploy.zabbix.metrics                      # 4 items, 4356 hourly values with timestamps in the past
K='vfs.fs.pused[/var/lib/postgresql]'
OPT="--threshold 95 --days 56 --season-hours 168 --horizon-hours 336"
uv run python -m predict.zabbix --item db-prod-01 "$K" $OPT                      # prints, writes nothing
uv run python -m predict.zabbix --item db-prod-01 "$K" $OPT --forecaster linear  # the straight line, to compare
uv run python -m predict.zabbix --item mail-ex-01 mail.queue.size --item web-portal-01 web.response.time --days 28
uv run python -m deploy.zabbix.native                       # what Zabbix timeleft() says on the same item
rm -f snow.db                                               # seed data again
uv run python -m predict.zabbix --item db-prod-01 "$K" --item db-prod-03 "$K" $OPT --open   # a note and an incident
uv run python -m predict.zabbix --item db-prod-01 "$K" --item db-prod-03 "$K" $OPT --open   # again: two counters, nothing else
sqlite3 -header -column snow.db "SELECT source, host, severity, status, occurrences, incident FROM alerts"
```

`--forecaster chronos` gives the open-weights model after `uv sync --extra forecast` (see `predict/openweights.py`).

The full console output on Zabbix 8.0.1 is in [demo-output-predict.txt](demo-output-predict.txt). The whole session, with the storm run again at the end, took 123 seconds, of which `metrics.py` took 35.

How the history gets into a real Zabbix. I wanted weeks of history without waiting weeks, so `metrics.py` sends every value through the sender protocol with its own `clock` in the past, oldest first, 250 values per request. Zabbix 8.0.1 took all of them: 1257 values per disk item (2 November to 24 December) and 921 for the two others, "processed" in the answer of the trapper and readable through `history.get` one or two seconds after the last request. Three things I had to get right:

- The items keep 90 days of history (`"history": "90d"`). The default is 31 days, and the housekeeper deletes what is older. I did not wait for a housekeeper run to see it happen.
- `history.get` reads one table per value type and its default is the unsigned one. A float item asked without `"history": 0` returns an empty list and no error. The client always sends the type of the item.
- "Allowed hosts" on the items, for the same reason as the checks above.

A second run of `metrics.py` sends only the hours that are newer than what the item has ("1257 values already there, nothing newer to send").

What the real run showed, with the invented series as the only truth available:

| Who answers "when does the disk of db-prod-01 reach 95 %" | Answer | Interval |
|---|---|---|
| The invented series itself | 210 h after the capture | |
| `seasonal_trend`, the default forecaster | 207 h | 205 h to 212 h |
| `linear`, on the 56 days | 245 h | 204 h to 284 h |
| Zabbix `timeleft(...,56d,95)` | 245 h (882161 s) | none |
| Zabbix `timeleft(...,14d,95)` | 271 h (975327 s) | none |
| `chronos` (amazon/chronos-3-tiny, zero-shot, CPU) | 335 h | 195 h to more than 336 h |

- Zabbix and my `linear` agree on the same window, which is what I expected: both fit a straight line. The series has a weekly sawtooth (a cleanup every Sunday), and a straight line reads it as noise. `seasonal_trend` knows the week and lands 3 hours from the truth.
- The open-weights model is the furthest away on this question, 14 days ahead. Its interval is open on the late side (195 h to more than 336 h), so it says little. The command took 12 seconds with the import and the loading of the model. In the backtest of `predict/results/latest.md` it answers 10 of the 14 origins where an answer was due, with a mean error of 50.5 hours, against 3.2 for `seasonal_trend` and 33.3 for `linear`.
- This is one invented series with a shape that suits `seasonal_trend`. It does not say that a rule beats a model on a real server.
- Detection: `metrics.py` adds 150 messages to the last three hours of the mail queue and says so. The rule reported exactly those three hours, with the expected value and the band, and nothing on the response time.
- `--open`: db-prod-01 has an open incident in the seed data (INC0010003), so its prediction went there as a work note and the priority stayed 3. db-prod-03 had none, so one incident was opened, INC0010009, priority 4, DBA-Team. The second run answered "repeat" twice: `occurrences` went to 2, still 9 incidents in all, and no new note. `zabbix_mcp.sync --dry-run` right after found 0 problems: a prediction is not a Zabbix problem and nothing was acknowledged.
- The title of the incident is the whole sentence of the prediction, about 250 characters. That is long for a title and I left it for now.
- The storm, run again at the end of the same session: 12 problems in, 1 incident created on db-prod-01, 10 folded, 12 of 12 acknowledged, then 12 checks cleared. Same numbers as before.

Checked on the real server, not in the capture:

- Trends follow the backfill. After the values of one item went in oldest first, `trend.get` counted 1256 hourly rows for 1257 values (the current hour is not flushed yet), and 920 for 921. That matters for the Zabbix functions that read trends (`trendstl`, `baselinewma`). I did not run those: my one try at `trendstl` was refused for its time shift and I stopped there.
- `item.get` ignores a parameter it does not know, `history.get` refuses it. `history.get` accepts only `itemid`, `clock` and `ns` as sort field, and `item.get` refuses to sort by `value_type`. A float comes back as `"64.4"`, an unsigned value as `"216"`. Values sent without `ns` get one from the server, counting up. The fake Zabbix of the tests answers that way now.
- The fifth MCP tool, `predict_zabbix_metric`, through a spawned stdio server process: the list of numeric items of a host, the same 207 h for the disk, the three anomalies of the mail queue, and an error as data for an unknown host.

Not verified: Zabbix 7.0 for this part (the storm above ran on both, this did not), an item fed by a real agent at an irregular pace, and what the housekeeper does to values older than the history period.

## A template that watches the pipeline

`template/` holds a Zabbix template, "Servicedesk agent by HTTP", that reads the health of the sync from `zabbix_mcp/pipeline.py`. Its own [README](template/template_servicedesk_agent_by_http/7.0/README.md) lists the macros, items and triggers, and [template/SUBMISSION.md](template/SUBMISSION.md) holds the steps to propose it to the Zabbix community templates repository, which I have not done. `template_check.py` imports it, creates the host `servicedesk-pipeline`, and prints every item value and trigger state. Start from the Zabbix of the first block (`up -d` and the `eval` of the seed), then:

```bash
uv run python -m zabbix_mcp.pipeline --serve 127.0.0.1:9108 &
rm -f snow.db
uv run python -c 'from servicenow_mcp import store; store.reset()'   # the seed data: the endpoint reads a database, it never creates one
uv run python -m deploy.zabbix.template_check               # import, host, wait for values, print
uv run python -m deploy.zabbix.fire --storm
uv run python -m zabbix_mcp.sync --no-fold                  # 12 problems on 5 incidents
uv run python -m deploy.zabbix.template_check --no-import   # fold ratio 2.4, "Storm is not being folded"
rm -f snow.db
uv run python -m zabbix_mcp.sync                            # 12 problems on 1 incident (the sync creates the database)
uv run python -m deploy.zabbix.template_check --no-import   # fold ratio 12, "Storm folded on this server"
ZABBIX_TOKEN=wrong uv run python -m zabbix_mcp.sync         # twice: "Sync is failing"
uv run python -m deploy.zabbix.template_check --no-import --macro '{$SERVICEDESK.SYNC.MAX_AGE}=30s'
uv run python -m zabbix_mcp.sync                            # a good run, then wait 30 s: "No successful sync for more than 30s"
uv run python -m deploy.zabbix.template_check --no-import --macro '{$SERVICEDESK.SYNC.MAX_AGE}=30s'
uv run python -m zabbix_mcp.sync                            # one more run clears it
uv run python -m deploy.zabbix.template_check --no-import --macro '{$SERVICEDESK.SYNC.MAX_AGE}=30s'
```

The full console output on Zabbix 8.0.1 is in [demo-output-template.txt](demo-output-template.txt), the same session on 7.0.33 in [demo-output-template-7.0.txt](demo-output-template-7.0.txt). Both start from a new database (`down -v`, then `up -d`), so the import is a first import on both. They took 456 and 446 seconds, most of it waiting for the next poll. They replace the two captures of the first version of the template, made earlier the same day: the template has since been renamed and changed, and every line in them comes from the file as it is now.

What I measured, the same on both versions unless said:

- The import goes through `configuration.import` with the file as it is in this folder. An export of the template from 7.0.33 is that file again, apart from two empty lines of the description that Zabbix writes with eight spaces. From 8.0.1 the export is an 8.0 file (`version: '8.0'`, no `delay` on dependent items), so there the comparison says nothing.
- 30 items on the host: the HTTP agent item, 25 dependent items, and 4 discovered for db-prod-01. In the seed data it is the only server that at least two others depend on (five do, one of them through mail-ex-01).
- Without a database file the endpoint answers `{"error": "cannot read the incident database: no incident database at ..."}` with HTTP 500, and creates nothing. That one is a `curl` on the Mac, Zabbix was not polling yet.
- An empty error message is stored as an empty string, the item stays supported. The message of a wrong token (86 characters) is stored whole in the text item.
- A macro with a time suffix works as the right side of a comparison: `last(...)>{$SERVICEDESK.SYNC.MAX_AGE}` with `15m`, and `7d` for the age of the oldest incident.
- The ten triggers, each seen in the problem state. "Oldest open incident is older than 7d" fires from the start, because the seed data has incidents opened in October.
- The quiet state is not ten triggers at rest. With nothing wrong and one sync done, 7.0.33 showed 1 trigger in the problem state (the October incidents) and 8.0.1 showed 2: by then its built-in host "Zabbix server" had raised "Linux: Zabbix agent is not available (for 3m)", which the sync counts as a problem on a host missing from the CMDB. On 7.0.33 the same count appears later in the session. With `{$SERVICEDESK.UNMATCHED.MAX}` raised to 1 on the host, that trigger closed.
- The storm: fold ratio 2.4 and "Storm is not being folded" with `--no-fold`, ratio 12 and "Storm folded on this server" when folded. "Storm is not being folded" stayed quiet in the folded case and with nothing tracked (ratio 0).
- A limit closes under the line, not at it. The folded storm leaves 2 open incidents on db-prod-01. With `{$SERVICEDESK.ROOT.INCIDENTS.MAX}` at 1 the trigger fired, at 2 it stayed in the problem state (2 is not under 2), at 3 it closed. I moved the limit, not the count.
- The items with "Discard unchanged with heartbeat" keep their value between two changes: `template_check.py` prints them with "(unchanged, not stored again)" and no longer counts them as missing. They took the new value when it changed.
- The dependency: after two failed runs "Sync is failing" fired, and with the limit lowered to 30 seconds "No successful sync for more than 30s" stayed quiet. Once a run had worked again and the last success was about 56 seconds old, it fired alone.
- A sync through the MCP tool is recorded: I called `sync_zabbix_problems` in place of the command line for the run that clears "No successful sync", and the next check read a last success 4.2 seconds old (8.0.1) and 5.5 seconds old (7.0.33).
- The endpoint stopped: after 30 seconds without data (lowered from 5 minutes) "Metrics endpoint is not answering" fired, now with severity High, and the items said "Failed to connect to host.docker.internal:9108". Started again, it cleared.

Things I had to get right:

- The address. An HTTP agent item is fetched by the Zabbix server, and in this demo the server is in a container, so 127.0.0.1 is the container. With colima on a Mac the container reaches the endpoint on the Mac as `host.docker.internal`, also when the endpoint listens on 127.0.0.1 only. That is what `template_check.py` sets in `{$SERVICEDESK.URL}`. I have not tried Docker Desktop or Linux.
- The feedback loop. The problems of the template are Zabbix problems on a host that is not in the CMDB. The sync counted them as "on hosts missing from the CMDB", which fired the trigger of that name, whose problem was counted on the next run: 3, then 4, then 5 unmatched problems, and a trigger that could never close. The sync now leaves alone the problems that carry the template tag `target: servicedesk-agent` and prints how many ("3 problems about this pipeline itself ... left alone").
- The configuration cache. A macro changed through the API is used by the server after its next cache reload, up to 10 seconds later. My first check read the triggers too early and showed "More than 0 problems left unacknowledged" as fine with a value of 1. The script now waits for values that are 15 seconds newer than the change.

- The start of the server on 8.0.1. In one of the three starts on a new database that I made for the captures of this template, the first one, the Zabbix 8.0.1 server logged `cannot initialize supervisor client: Cannot connect to service "supervisor"` six seconds after its start and stopped itself a minute later with exit code 0, while the frontend and the API went on answering. The seed passed, the template imported, and no item ever got a value: `template_check.py` said "25 items without a fresh value" and ended with exit code 1. `docker compose ps -a` shows it (`zabbix-server` is "Exited"). I removed the volume and started again, and that start held. The compose file has no restart policy and I have not added one, since I could not provoke the stop on purpose to test it. I did not see this on 7.0.33 (two starts), and the third start on 8.0.1, the one of the present capture, held.

Not verified: Zabbix 7.4, a Zabbix proxy, the dashboard in a browser (imported, and the API lists its eight widgets with their items and graphs, but I have not looked at the page), more than one root cause candidate, a count that crosses a limit back and forth, and anything longer than eight minutes: nothing is known about the hourly heartbeat or about 7 days of history. The template has not been submitted to the community repository.

- `metrics.py` and `native.py` use `ZABBIX_URL` and `ZABBIX_TOKEN` from the seed. The token belongs to the default administrator of the image, which is why it may create items. `native.py` creates two calculated items that Zabbix computes every 15 seconds.

- `seed.py` logs in with the default account of the official image (`Admin`, override with `ZABBIX_USER` and `ZABBIX_PASSWORD`), so use it on a local demo only. It prints `export ZABBIX_URL=...` and `export ZABBIX_TOKEN=...` and writes the token nowhere. You can run it again: it creates only what is missing and issues a new token, valid for 7 days.
- `fire.py` speaks the Zabbix sender protocol in about 20 lines of Python, no `zabbix_sender` needed. Each check is a trapper item that holds 0 or 1, with a trigger on it. The list is in `checks.py`.
- The web interface is on http://127.0.0.1:8080 if you want to see the problems and the acknowledgements (Monitoring, Problems).
- `ZABBIX_TAG=alpine-7.0-latest` in front of the `docker compose` commands gives Zabbix 7.0 LTS. I ran the demo on 7.0.33 and 8.0.1 with the same numbers, both captures are in this folder.
- One thing I learned on the way: Zabbix 8.0 accepts trapper values from the server itself only, unless the item says otherwise. Behind Docker the values arrive from the bridge address, so the seed sets "Allowed hosts" on its items. It opens them to any sender only when `ZABBIX_URL` is on this machine. For any other Zabbix it stops and asks for `ZABBIX_TRAPPER_HOSTS`.
