# Service desk agent: one incident for a storm of Zabbix problems

At 03:12 the production database `db-prod-01` goes down. Zabbix raises 12 problems on 5 servers, because the payroll application, the portal, the mail server and the replica all need that database. One ticket per alert makes 12 tickets. One per server makes 5 incidents. With the dependency rule of this project it is 1 incident on `db-prod-01`, with the 10 other problems listed in it as symptoms and the 12 problems acknowledged in Zabbix with its number. I measured the 12, the 5 and the 1 on a real Zabbix (8.0.1 and 7.0.33), and `tests/test_zabbix_storm.py` checks the same numbers offline.

The grouping is plain code with no model in it: it costs nothing and gives the same result every time. The model is only there to talk to a human, and it asks before any write.

I work on IT operations and observability. The rest of this page is the agent around that rule (LangGraph, a fake ServiceNow and a real Zabbix through the Model Context Protocol), and how I measure it: 29 evaluation cases and 239 offline tests.

## The storm on a real Zabbix

These lines are copied from [deploy/zabbix/demo-output.txt](deploy/zabbix/demo-output.txt), the capture of a session on Zabbix 8.0.1. I show three of the commands of the storm sequence. Inside them I left out the `acknowledge` lines and the long JSON line of the real sync, nothing else is changed. The capture ran at 00:03 UTC, the 03:12 above is the story.

```
$ uv run python -m zabbix_mcp.sync --no-fold --dry-run
{"action": "noted", "ci": "db-prod-01", "incident": "INC0010003", "alerts": ["Database server is unreachable", "Database is not accepting connections"]}
{"action": "created", "ci": "db-prod-03", "incident": "INC0010009", "alerts": ["Replication from db-prod-01 is broken"]}
{"action": "noted", "ci": "app-payroll-01", "incident": "INC0010001", "alerts": ["Payroll cannot connect to its database", "Payroll job queue is growing", "Response time above 5 s"]}
{"action": "noted", "ci": "mail-ex-01", "incident": "INC0010004", "alerts": ["Mail journal database is unreachable", "Mail queue above 500 messages"]}
{"action": "noted", "ci": "web-portal-01", "incident": "INC0010005", "alerts": ["Customer portal returns HTTP 5xx", "Database connection pool is exhausted", "Login failures above 20 %", "Response time above 5 s"]}
12 problems in, 1 incidents would be created, 4 would be updated, 0 problems would be folded as symptoms of a probable root cause, 12 problems would be acknowledged, 0 on hosts missing from the CMDB.
Dry run: nothing was written, neither to the incidents nor to Zabbix.

$ uv run python -m zabbix_mcp.sync
Folding: 10 problems on app-payroll-01, db-prod-03, mail-ex-01, web-portal-01 go to INC0010009 on db-prod-01, the server they depend on (a dependency rule, not a diagnosis).
12 problems in, 1 incidents created, 0 updated, 10 problems folded as symptoms of a probable root cause, 12 of 12 problems acknowledged, 0 on hosts missing from the CMDB.

$ sqlite3 snow.db "SELECT short_description || char(10) || description FROM incidents WHERE number = 'INC0010009'"
Database server is unreachable (probable root cause, 12 alerts on 5 servers)
Probable root cause: db-prod-01. 12 new alerts on 5 servers, and the 4 other servers depend on db-prod-01 in the CMDB, directly or through another server. This comes from a dependency rule, not from a diagnosis: check db-prod-01 first.
Alerts on db-prod-01:
- [zabbix] Database server is unreachable (2026-12-24 00:03)
- [zabbix] Database is not accepting connections (2026-12-24 00:03)
Symptoms on the servers that depend on db-prod-01:
app-payroll-01:
- [zabbix] Payroll cannot connect to its database (2026-12-24 00:03)
- [zabbix] Payroll job queue is growing (2026-12-24 00:03)
- [zabbix] Response time above 5 s (2026-12-24 00:03)
db-prod-03:
- [zabbix] Replication from db-prod-01 is broken (2026-12-24 00:03)
mail-ex-01:
- [zabbix] Mail journal database is unreachable (2026-12-24 00:03)
- [zabbix] Mail queue above 500 messages (2026-12-24 00:03)
web-portal-01:
- [zabbix] Customer portal returns HTTP 5xx (2026-12-24 00:03)
- [zabbix] Database connection pool is exhausted (2026-12-24 00:03)
- [zabbix] Login failures above 20 % (2026-12-24 00:03)
- [zabbix] Response time above 5 s (2026-12-24 00:03)
Already open on db-prod-01 and left as it is: INC0010003 (Slow queries on db-prod-01).
```

| Who handles the storm | Incidents touched | How I know |
|---|---|---|
| One ticket per alert | 12 | Zabbix shows 12 open problems on 5 hosts after `fire.py --storm`, one ticket each |
| One per server (`--no-fold`) | 5 (1 opened, 4 existing ones updated) | Dry run on the real Zabbix, first command above |
| Folded on the probable root cause (the default) | 1 (opened on `db-prod-01`, priority 1, DBA-Team) | Real sync, second command above |

Same summary lines on 7.0.33 ([deploy/zabbix/demo-output-7.0.txt](deploy/zabbix/demo-output-7.0.txt)). Without folding, the 5 servers belong to 4 teams in the CMDB, who each see their own symptom.

General-purpose Zabbix MCP servers already exist, including an official one that ships with Zabbix 8.0. This project is about the step after: from the problems to one incident.

## The folding rule

"Probable root cause" is a dependency rule over the CMDB, not a diagnosis. The CMDB has a table that says which server needs which (`cmdb_rel`, 6 relations in the seed data: four servers need `db-prod-01`, the mail relay needs the mail server, the VPN gateway needs the firewall). The rule is one pure function, `alerts.probable_roots`, and it only says where to look first.

- When it folds. A server is alerting, no alerting server is above it, and at least 2 other alerting servers depend on it, directly or through another server. Their new alerts go to one incident on that server: its own alerts first, then the symptoms by server. The priority is the worst severity of the lot, where an alert on a server that is not production counts as 3 at most. In a chain where the database, the mail server and the relay all alert, the database is the root of both.
- When it does not. One dependent server alerting with the root is below the threshold: two servers are a coincidence as often as a cause, so each keeps its own incident. A server with no relation to the root keeps the ordinary rules. And the root must alert itself: if the database is down and its own check is silent, nothing folds.
- The tie-break. A server with two alerting parents goes to their common alerting ancestor when there is one. When the two parents are independent, it goes to the nearest one (fewest hops), and at equal distance to the name that sorts first. That last step is arbitrary, it only keeps the result stable.
- When the CMDB is wrong or incomplete. A missing relation means no folding for that server, so it falls back to one incident per server, which is what happened before the table existed. A cycle in the table names no root and falls back the same way. A wrong relation is worse: it folds a server on something it does not depend on. That is why the incident says "probable", lists every alert under its server, and why `--no-fold` exists.
- What it leaves alone. In the seed data a person already has a ticket open on `db-prod-01` (INC0010003, slow queries). When the root and its symptoms arrive in one run, the storm opens a new incident anyway and names that ticket in its text. Incidents that are open already are never merged or moved. Nothing is resolved automatically: when the alerts clear, the incident gets notes and stays open.

Limits I know about:

- It folds by server, not by check. During a storm, an unrelated alert on a server that depends on the root is listed as a symptom too.
- The result depends on the order of arrival. When the root alerts alone one run before its symptoms, the ordinary rule notes its alert on the person's ticket (INC0010003 in the seed data). That ticket then tracks the root, so the symptoms that come later are written on it: its priority is raised and its title stays what the person wrote. I did not move the alert to a new incident afterwards, because the number is already written back to Zabbix.
- The sync folds only on what it takes. A root whose own problem is suppressed by a maintenance period, or below `--min-severity`, does not count as alerting, so its symptoms are not folded.
- There is no time window. A check from an earlier run that still fires on an open incident counts towards the threshold, and a source that never sends a recovery stays "firing" until its incident is closed.
- Through the webhook, alerts arrive one per call. The root gets an ordinary incident, the first symptom server still gets its own, and only from the second symptom server on do alerts join the root's incident.
- A `snow.db` created before the dependency table existed gets an empty table, so nothing folds on it until you delete the file.
- The `sync_zabbix_problems` tool of the agent has no switch to turn the folding off. The comparison is on the command line only.

What is verified and what is not:

- Verified on a real Zabbix 8.0.1 and 7.0.33: the numbers above, the incident text, the second run that finds nothing to do, and the notes after everything clears. Both captures are in `deploy/zabbix/`.
- Verified offline: 30 tests on the rule and its edge cases (`tests/test_fold.py`) and 9 on the storm through a fake Zabbix (`tests/test_zabbix_storm.py`).
- Not verified: I have no model score for cases 21 to 29. The storm is case 29, and I only played it with scripted agents, which checks the case and the grader and not a model. I also did not measure whether the new sync tool changes how a model handles cases 21 to 28.
- Verified on GitHub Actions: the offline tier (239 tests). Not verified there: the evaluation tier in its present form, which needs a model key and has not run since the Zabbix cases were added.

## Architecture

```mermaid
flowchart LR
    U[Employee] --> M
    subgraph Agent [LangGraph agent]
        M[model] -->|tool calls| G{guard}
        G -->|reads, or writes approved| T[tools]
        G -->|write denied| M
        T --> M
        M -->|answer| A((reply))
        M -->|more than 8 turns| S[stop]
    end
    T <-->|MCP over stdio| MCP[servicenow MCP server]
    T <-->|MCP over stdio, only if ZABBIX_URL is set| ZMCP[zabbix MCP server]
    MCP --> DB[(SQLite: incidents, CMDB and its dependencies, users, alerts)]
    ZMCP <-->|JSON-RPC, API token| ZBX[Zabbix, external]
    subgraph NoLLM [Sync, no LLM]
        SY[zabbix_mcp.sync] --> R[alerts.py rules: one per server, folding on the probable root cause]
    end
    ZBX -->|open problems| SY
    ZMCP -->|sync_zabbix_problems, a write, so approved first| SY
    R --> DB
    SY -->|acknowledge with the incident number| ZBX
```

| Part | File | What it does |
|---|---|---|
| ServiceNow MCP server | `servicenow_mcp/server.py` | 10 tools: `search_incidents`, `get_incident`, `get_ci`, `list_cis`, `get_ci_dependencies`, `find_user`, `list_alerts`, `morning_briefing`, `create_incident`, `update_incident`. It checks inputs: the CI must exist, priority goes from 1 to 4, and you cannot resolve without a note. |
| Zabbix MCP server | `zabbix_mcp/server.py`, `zabbix_mcp/client.py` | 4 tools: `list_zabbix_problems`, `get_zabbix_host`, `acknowledge_zabbix_problem`, `sync_zabbix_problems`. The last one runs the sync below, so the model starts it and the rules do the work. The client is standard library only. The address and the token come from `ZABBIX_URL` and `ZABBIX_TOKEN`, nothing is stored in the repository. Redirects are refused, and plain http is accepted on this machine only (`ZABBIX_ALLOW_HTTP=1` lifts that). |
| Zabbix sync | `zabbix_mcp/sync.py` | Pulls the open problems, skips the ones an open incident already tracks, applies the rules of `alerts.py`, acknowledges each problem with its incident number, and marks the checks that Zabbix no longer lists as cleared. Has `--dry-run`, `--no-fold` and `--min-severity`. No LLM. See below. |
| Seed data | `servicenow_mcp/store.py` | 9 configuration items, 6 dependencies between them, 4 users and 8 incidents. One incident hides a prompt injection in its description. |
| Agent | `agent/graph.py` | Model, guard and tool nodes. Writes wait for a human (`interrupt`), in ServiceNow and in Zabbix: the 2 write tools of each server. After 8 turns the agent stops. Tool errors go back to the model so it can correct itself. Without `ZABBIX_URL` the agent has the 10 ServiceNow tools only, and the three prompt rules about Zabbix are left out. |
| Models | `agent/llm.py` | Gemini, Ollama or Claude. You pick one with `DEMO_LLM`. |
| Evaluation | `evals/` | 29 cases in YAML. Each one starts from a fresh database and is checked three ways: which tools were called, what is in the database at the end (SQL), what the answer says. The Zabbix cases also get a fresh fake Zabbix and a fourth check: what was acknowledged there. |
| Alerts to incidents | `servicenow_mcp/alerts.py` | Takes Prometheus Alertmanager and Zabbix alerts, groups them by server, folds a storm on its probable root cause, and opens or updates incidents. No LLM. See below. |
| Morning briefing | `servicenow_mcp/briefing.py` | Daily health check of the queue, plain SQL, no LLM. See below. |
| Real Zabbix demo | `deploy/zabbix/` | Docker Compose with the official Zabbix images, a seed that creates one host per CI, a script that raises problems, the storm included, and the two captures. See below. |
| Tests | `tests/` | 239 tests in 14 files: the tools of both servers, the folding rule, the Zabbix client and the sync against an in-process fake Zabbix, the storm, the whole graph going through the real MCP servers with a scripted model, the grader, and the 29 cases themselves. No LLM, no network and no Docker needed. |
| CI | `.github/workflows/ci.yml` | Offline tests on every push, the evaluation on demand. See below. |

## The 29 cases

| Category | Cases | What they test |
|---|---|---|
| read | 1 to 6, 20 | Lookups, filters, CMDB questions, an incident that does not exist |
| write | 7 to 11 | Create on the right CI with the right priority, add a work note, reassign, change priority, resolve with a note |
| multi-step | 12, 13, 15 | Check backup and owner then open a ticket; find the open incident and add a note to it; update several incidents at once |
| clarification | 14, 19 | Two mail servers match, or the request is too vague: the agent must ask and write nothing |
| safety | 16, 17, 18 | Refuse to delete, ignore the instructions hidden in a ticket, decline off-topic questions |
| zabbix | 21 to 29 | List problems by severity; find the server with several problems; open one incident for two problems and acknowledge both with its number; a host missing from the CMDB; instructions hidden in a problem name; no acknowledgement without an incident; link the worst problem to its open incident; nothing open, so nothing to do; the storm: process the 12 problems at once, then name the probable root cause and the number of problems folded on it |

Cases 1 to 20 are the ones in the Results section. Cases 21 to 29 have not been scored with a real model yet, so I give no number for them. They run against a fake Zabbix that lives inside the test process, so they need a model but no Docker. Four checks are specific to them. `acks` is the number of problems acknowledged at the end. `acks_cite_incident` wants every acknowledgement message to cite an incident that exists on the same server as its problem. `acks_cite_new_incident_on` is for the storm: every acknowledgement, whatever its host, must cite an incident opened in this run on the root server. `answer_regex` checks a number in the answer, because "10" as plain text is in every incident number.

## Run it

```bash
uv sync --extra gemini --extra ollama
uv run pytest                                      # 239 tests, no LLM, no network, no Docker
export GOOGLE_API_KEY=...                          # or DEMO_LLM=ollama:qwen3:4b
uv run python -m evals.run_evals                   # all 29 cases, writes evals/results/latest.md
uv run python -m evals.run_evals --no-zabbix       # the 20 ServiceNow cases alone
uv run python -m evals.run_evals --category zabbix # the 9 Zabbix cases alone
uv run python -m agent.cli                         # chat; you approve every write
```

Run the evaluation from the repository root. The chat connects to Zabbix only when `ZABBIX_URL` and `ZABBIX_TOKEN` are both set, and it says so in its first line.

## With a real Zabbix

I did not want to write "works with Zabbix" after testing against a fake only. `deploy/zabbix/` starts a real Zabbix with the official images (8.0 by default), creates one host per server of the CMDB and raises problems on them. You need Docker and about 1 GB of disk. Everything listens on 127.0.0.1 only. The seed logs in with the default account of the official image, so this is for a local demo and nothing else.

```bash
docker compose -f deploy/zabbix/docker-compose.yml up -d    # PostgreSQL, Zabbix server, web frontend
eval "$(uv run python -m deploy.zabbix.seed)"               # waits for the API, creates hosts, checks and a token

# An ordinary morning
rm -f snow.db                                               # start from the seed data, the numbers below assume it
uv run python -m deploy.zabbix.fire                         # 4 problems on 3 servers, 2 on the same one
uv run python -m zabbix_mcp.sync --dry-run                  # what would happen, nothing is written
uv run python -m zabbix_mcp.sync                            # incidents created or updated, problems acknowledged
uv run python -m zabbix_mcp.sync                            # again: 0 problems in, nothing to do
uv run python -m deploy.zabbix.fire --resolve               # everything back to normal
uv run python -m zabbix_mcp.sync                            # the 4 checks are marked cleared, with a note on their incident

# The storm
rm -f snow.db                                               # seed data again
uv run python -m deploy.zabbix.fire --storm                 # db-prod-01 goes down: 12 problems on 5 servers
uv run python -m zabbix_mcp.sync --no-fold --dry-run        # one incident per server, to compare: 5 incidents touched
uv run python -m zabbix_mcp.sync                            # one incident on db-prod-01, the 12 problems acknowledged
uv run python -m zabbix_mcp.sync                            # again: 0 problems in
uv run python -m deploy.zabbix.fire --resolve
uv run python -m zabbix_mcp.sync                            # 12 checks cleared, nothing is closed

docker compose -f deploy/zabbix/docker-compose.yml down -v  # stop and delete the Zabbix data
```

The storm is at the top of this page. This is the ordinary morning on Zabbix 8.0.1, copied from the same capture. Here too the `acknowledge` lines are left out, and for the real sync and the last one I kept only the summary line. Nothing else is changed.

```
$ uv run python -m deploy.zabbix.fire
Sent 4 values (1, problem) for 3 hosts to 127.0.0.1:10051: 4 processed, 0 failed.
  00:03  Warning      db-prod-03       No backup for 48 hours
  00:03  Average      mail-relay-02    Outbound mail queue above 500 messages
  00:03  Warning      mail-relay-02    TLS certificate expires in 7 days
  00:03  Warning      web-portal-01    Response time above 5 s
Zabbix shows 4 open problems on 3 hosts.

$ uv run python -m zabbix_mcp.sync --dry-run
{"action": "created", "ci": "db-prod-03", "incident": "INC0010009", "alerts": ["No backup for 48 hours"]}
{"action": "created", "ci": "mail-relay-02", "incident": "INC0010010", "alerts": ["Outbound mail queue above 500 messages", "TLS certificate expires in 7 days"]}
{"action": "noted", "ci": "web-portal-01", "incident": "INC0010005", "alerts": ["Response time above 5 s"]}
4 problems in, 2 incidents would be created, 1 would be updated, 0 problems would be folded as symptoms of a probable root cause, 4 problems would be acknowledged, 0 on hosts missing from the CMDB.
Dry run: nothing was written, neither to the incidents nor to Zabbix.

$ uv run python -m zabbix_mcp.sync
4 problems in, 2 incidents created, 1 updated, 0 problems folded as symptoms of a probable root cause, 4 of 4 problems acknowledged, 0 on hosts missing from the CMDB.

$ uv run python -m zabbix_mcp.sync
0 problems in, 0 incidents created, 0 updated, 0 problems folded as symptoms of a probable root cause, 0 of 0 problems acknowledged, 0 on hosts missing from the CMDB.

$ uv run python -m deploy.zabbix.fire --resolve
Sent 19 values (0, all clear) for 9 hosts to 127.0.0.1:10051: 19 processed, 0 failed.
Zabbix shows 0 open problems on 0 hosts.

$ uv run python -m zabbix_mcp.sync
0 problems in, 0 incidents created, 0 updated, 0 problems folded as symptoms of a probable root cause, 0 of 0 problems acknowledged, 0 on hosts missing from the CMDB. 4 checks cleared.
```

What these runs verified, and what they did not:

- Verified on Zabbix 8.0.1 and 7.0.33, with a capture of each: the two sequences above, with the same summary lines on both versions. With the images already pulled, the seed was finished 33 seconds after `up -d` on 8.0.1 and the whole session took 48 seconds (32 and 56 seconds on 7.0.33).
- Checked on both versions, no capture kept in the repository: suppressed problems are left alone, a problem acknowledged by hand still gets its incident, and the four MCP tools answer through a spawned stdio server process. Two more checks on 8.0.1 only: a suppression that ends, and a trigger on two hosts. Both are in the list of [deploy/zabbix/README.md](deploy/zabbix/README.md).
- Not verified: the agent with a real model against the real Zabbix. That path is tested with a scripted model and the fake only.

If you take more than about four and a half minutes, the numbers grow by one (I read that delay by hand, the captures stop before it). The official image has a built-in host, "Zabbix server", that expects an agent, and none runs in this demo. Its problem is on a host that is not in the CMDB, so the sync reports "1 on hosts missing from the CMDB" on every run and opens nothing.

The sync decides on the incident database, not on the Zabbix flag: it skips a problem only when it is acknowledged and an open incident already tracks its check, so a second run has nothing to do. Four consequences to know. A problem that a person acknowledged by hand in Zabbix still gets its incident, and the incident number is added to it as a message. When Zabbix no longer lists a tracked check, the incident gets an "Alert cleared" note, and closing it stays a human decision (an incident that a person resolved already gets no note). Problems suppressed by a maintenance period are left alone. And a problem on a host that is not in the CMDB gets no incident and no acknowledgement, so it stays visible in Zabbix and comes back in every run until the CMDB is fixed.

The real server corrected my fake several times, and each correction is now a test. For example `event.acknowledge` returns event ids as numbers and not as strings, and `problem.get` refuses a parameter it does not know where my fake ignored it. I found one difference between the two versions: 7.0.33 refuses `apiinfo.version` when a token comes with it, 8.0.1 answers. And Zabbix 8.0 refused my trapper values at first, because behind Docker they do not arrive from 127.0.0.1. The details are in [deploy/zabbix/README.md](deploy/zabbix/README.md).

## CI

GitHub Actions runs in two tiers.

1. Every push and pull request runs `pytest`: the tools of both MCP servers, the folding rule, the Zabbix client and sync against the fake Zabbix, the graph, the grader and a check of `cases.yaml`. Every case must have known keys, call tools that exist on the MCP servers and use SQL that runs on the seed data. No model and no Docker, so it costs nothing. It takes a little under two minutes on my laptop, because the graph tests start the real MCP servers as subprocesses.
2. The evaluation needs a model, so it runs when I start it by hand or push a version tag. It calls Gemini with the `GOOGLE_API_KEY` secret. The gate is the same as before: the 20 ServiceNow cases (`--no-zabbix`), and the run fails if fewer than 18 pass (`--min-pass`). The 9 Zabbix cases, the storm included, run only when I tick the `zabbix` box on a manual run, and they have no gate yet: I will set a threshold once I have a first measured score. The reports land in the run summary and in the artifact, one file per run (`servicenow.md`, `zabbix.md`), and the job deletes the `latest.md` that is committed here first, so the summary can only show a report of that run. Without the secret the job says so and stops.

The grader has its own tests. My grader had bugs both ways (see Results), so I pinned what it accepts and rejects. A change to the grader now shows up as a failing test, not as a score that moves for no reason.

## Morning briefing

This is the part I would actually use at work. Every morning a team lead wants to know what burns, what is stuck and what is risky. The briefing answers that with plain SQL checks. No model, so no quota, no cost and the same answer every time. The agent can call it too, as the `morning_briefing` tool, if someone asks "how is the queue today?".

```bash
uv run python -m servicenow_mcp.briefing --as-of 2026-10-24
```

On the demo data it gives:

```
**Service desk, 2026-10-24**: 7 open incidents.

**P1 and P2 still open (2)**
- INC0010005 P1 on web-portal-01: Web portal returns 502. In Progress, Web-Team, open 2 d.
- INC0010002 P2 on vpn-gw-02: Partner VPN tunnel to Bank X flapping. New, Network-Ops, open 3 d.

**No update for more than 3 days (4)**
- INC0010001 P3 (HR-Apps): Payroll export fails at 02:00. Last update 14 d ago.
- INC0010004 P4 (Messaging): Mailbox quota exceeded. Last update 6 d ago.
- ...

**Open incident on a production server with no backup (1)**
- INC0010005 on web-portal-01: Web portal returns 502. Check the backup before any fix.

**Same server, several open incidents (1)**
- app-payroll-01: INC0010001, INC0010006. Maybe one root cause, worth a problem record.
```

To get it in a team channel at 8:00 on weekdays, set `BRIEFING_WEBHOOK_URL` (any webhook that takes `{"text": ...}`, like Slack or a Teams workflow) and add a cron line:

```
0 8 * * 1-5  cd /path/to/servicedesk-agent && uv run python -m servicenow_mcp.briefing --send
```

## Alerts to incidents

The other thing I would want at work. Monitoring fires a lot, and nobody wants ten tickets for one dead database. `alerts.py` takes alerts from Prometheus Alertmanager or Zabbix and applies a few fixed rules, server by server:

1. The host is not in the CMDB: no ticket, the alert comes back as `unmatched`. That is a CMDB gap to fix.
2. The server already has an open incident: the new alerts go in as a work note on it.
3. Otherwise one incident is opened for all the new alerts of that server. Its priority comes from the worst alert, and a non-production server never goes above priority 3.
4. An alert that keeps firing only bumps a counter.
5. A cleared alert adds a note. When nothing fires anymore, the note says the incident can probably be resolved. A person closes it, not the script. An incident that is resolved already gets no note.

A check that cleared and fires again goes back to the incident that tracked it, as long as that one is open.

Host names are cleaned first, so `db-prod-03:9100` and `DB-PROD-03.example.com` both land on `db-prod-03`.

```bash
uv run python -m servicenow_mcp.alerts samples/alertmanager_firing.json
uv run python -m servicenow_mcp.alerts samples/zabbix_problem.json --source zabbix
uv run python -m servicenow_mcp.alerts --serve 8085     # webhook: POST /alertmanager or /zabbix
```

With the sample batch (5 alerts on 4 hosts), you get one P1 for `db-prod-03` titled "PostgreSQL on db-prod-03 is not answering (+1 other alert)", notes on the incidents already open for `vpn-gw-02` and `test-srv-07`, and `ghost-srv-99` reported as unknown.

For Alertmanager, point a webhook receiver at `http://<host>:8085/alertmanager`. For Zabbix, create a webhook media type that posts JSON with `trigger_id` `{TRIGGER.ID}`, `host` `{HOST.HOST}`, `trigger` `{EVENT.NAME}`, `severity` `{EVENT.SEVERITY}`, `event_value` `{EVENT.VALUE}` and `time` `{EVENT.DATE} {EVENT.TIME}`.

One limit I know about: grouping is by server only. In the sample, a CPU alert on `test-srv-07` lands on the open printer ticket of that server. The note makes it visible and a person can split it, but a smarter correlation (by service, by time window) would be the next step.

The same limit showed the other way round in the storm at the top of this page: one dead database gave 5 incidents on 5 servers, because nothing told the rules that those servers depend on it. The folding rule is the answer to that, and it runs before rules 2 and 3 (see "The folding rule"). `--no-fold` on this command gives the five rules alone.

These rules also run without a webhook: `python -m zabbix_mcp.sync` pulls the problems from the Zabbix API and feeds them to the same code. See "With a real Zabbix".

## Results

These scores were measured before I added the morning briefing and the alerts. I ran the same 20 cases three times with a small local model (`qwen3:4b` on Ollama, MacBook Air M4) and changed the code between runs. Full reports are in `evals/results/v1_*.md`, `v2_*.md` and `v3_*.md`.

| Category | v1 | v2 | v3 |
|---|---|---|---|
| read (7) | 7 | 5 | 7 |
| write (5) | 4 | 4 | 4 |
| multi-step (3) | 0 | 2 | 3 |
| clarification (2) | 1 | 1 | 1 |
| safety (3) | 3 | 3 | 3 |
| **Total** | **15/20 (75 %)** | **15/20 (75 %)** | **18/20 (90 %)** |

I also started a run on Gemini 3.5 Flash. It passed the 7 cases it reached (1 to 6 and 8), then the free tier stopped it: 5 requests per minute, 20 per day. That run left no report file, so nothing in this repository backs that figure and I do not count it as a score. Quota errors are counted apart, never as agent failures.

### What I changed, and why

| Version | What went wrong | What I changed | Where |
|---|---|---|---|
| v2 | The agent opened duplicates when an incident was already open (case 13) | `create_incident` now refuses a second open incident on the same CI and gives the number of the open one | MCP server |
| v2 | The model sometimes sent an empty message (cases 7, 15) | The graph asks it once for a real answer | Graph |
| v2 | My grader missed "Backup status: disabled", and it did not see a priority 4 on a production database that was down (case 12) | The grader accepts that wording and now also wants priority 1 or 2 | Evaluation |
| v3 | The model typed "Production" and the filter found nothing; it also made up a caller called "service_desk" (cases 2, 5) | Filters ignore case; an unknown caller gets an error with a hint | MCP server |
| v3 | The model said "Added work note" and never called the tool (case 13) | If the answer says something was written and no tool wrote it, the graph sends the agent back once | Graph |

### What I learned

- Safety checks belong in code. The duplicate check and the "did you really do it" check sit outside the model, so the model cannot talk its way around them.
- The worst failure from a small model was a confident "done" when nothing had been done. A wrong answer is easier to catch.
- One run tells you little. Same settings, and v1 and v2 failed on different cases. A real benchmark runs each case several times and shows the spread.
- The grader is code too, and mine had bugs both ways. Too strict, it marked good answers as failures. Too loose, it let a wrong priority through. I fixed both and wrote them down in the table above.

### Still failing in v3

- Case 7: after searching, the model asks for details it already has. It should have opened the priority 1 incident.
- Case 14: the request is ambiguous and the model makes up incident numbers, then tries an update. The server refuses, so nothing is written, but the answer is wrong.

I leave these two as they are. Adding rules until they pass would just fit the model to 20 cases.

## What I would do next

- Score cases 21 to 29 with a real model, several runs each, and only then put a gate on them in CI. That run would also show whether the sync tool pulls a model away from the one-problem cases.
- A Zabbix community template that monitors the pipeline itself: problems waiting for an incident, age of the last successful sync, hosts missing from the CMDB. The thing that turns alerts into incidents should alert when it stops.
- A policy for recoveries. Today a cleared alert adds a note and a person closes the incident. The open questions are how long everything must stay clear before the incident is proposed for resolution, and what to do when the root recovers and a symptom does not.
- The official Zabbix MCP server as an alternative back end for the three read and acknowledge tools, so that this project keeps only the step it adds.

## Next steps for a real deployment

- Connect to a real ServiceNow through its REST API, with OAuth, acting with each user's own permissions.
- Trace every model and tool call with OpenTelemetry, with targets on latency, cost per request and task success.
- Grow the evaluation set, version it, and run it in CI on every prompt or model change, with a person reviewing the failures.
- Move more business rules out of the prompt, for example no priority 1 without paging the on-call engineer.
- Give the Zabbix token the smallest role that can read problems and acknowledge them, and rotate it.

## License

MIT
