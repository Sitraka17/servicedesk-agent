# Servicedesk agent by HTTP

## Overview

This template watches a pipeline that turns Zabbix problems into incidents, from the Zabbix side. The pipeline is [servicedesk-agent](https://github.com/Sitraka17/servicedesk-agent): a sync reads the open problems through the Zabbix API, opens or updates incidents, folds a storm of problems into one incident on its probable root cause (a dependency rule on the CMDB), and writes the incident number back as an acknowledgement.

Such a pipeline fails quietly. When the sync stops, Zabbix keeps showing problems and nobody gets a ticket. The template answers four questions on one host:

- Is the sync running, and did its last run work?
- Are problems left without an incident number?
- When many problems fire together, do they land on few incidents (folded) or on one incident each?
- Which servers are root cause candidates, and is a storm folded on one of them right now?

One HTTP agent item reads a JSON document, 25 dependent items take their value from it with JSONPath, and a low-level discovery rule creates four more items per root cause candidate. No agent, no script, no external check.

The incident side of servicedesk-agent is a small SQLite store that stands in for a ticketing tool. It is a personal project with invented data, not a product. The template is useful to people who run that pipeline or who want a worked example of a JSON health endpoint read with one master item, dependent items and discovery.

## Requirements

- Zabbix 7.0 or newer.
- servicedesk-agent with its metrics endpoint (Python 3.11 or newer, standard library only for the endpoint):
  `python -m zabbix_mcp.pipeline --serve 127.0.0.1:9108`
- The Zabbix server, or the proxy that monitors the host, must reach that address over HTTP.

The endpoint only answers `GET /metrics.json`, has no authentication and opens the incident database read-only. When the database file is missing it answers a 500 that names the path, it does not create one. It listens on 127.0.0.1 unless told otherwise. The document holds server names from the CMDB, so open it to the Zabbix server only.

## Setup

1. Start the endpoint on the machine that holds the incident database, next to the sync, with `SNOW_DB` set to the same file as for the sync: `python -m zabbix_mcp.pipeline --serve HOST:PORT`. Check it with `curl http://HOST:PORT/metrics.json`.
2. Run the sync on a schedule (`python -m zabbix_mcp.sync`). Every real run leaves one row in the incident database, whether it was started from the command line or through the MCP tool `sync_zabbix_problems`. A dry run leaves none. The endpoint reads those rows, so the numbers survive a restart of the endpoint.
3. Import `template_servicedesk_agent_by_http.yaml` (Data collection, Templates, Import).
4. Create a host for the pipeline, or take the host of the machine that runs it, and link the template. No interface is needed.
5. Set `{$SERVICEDESK.URL}` on the host to the address of the document as the Zabbix server or proxy reaches it.
6. Set `{$SERVICEDESK.SYNC.MAX_AGE}` to a little more than two periods of your schedule. The default of 15 minutes suits a sync that runs every 5 minutes.

The sync leaves the problems of this template alone: it recognises them by the template tag `target: servicedesk-agent`. Without that, "the sync is failing" would be a problem the sync tries to open a ticket for, and the trigger on hosts missing from the CMDB would count its own problem on the next run and never close. Keep the tag.

## Macros

| Macro | Default | Description |
|---|---|---|
| `{$SERVICEDESK.URL}` | `http://127.0.0.1:9108/metrics.json` | Address of the metrics document, as the Zabbix server or proxy reaches it. |
| `{$SERVICEDESK.INTERVAL}` | `1m` | Polling interval of the metrics endpoint. |
| `{$SERVICEDESK.NODATA}` | `5m` | Time without a value before the endpoint counts as not answering. |
| `{$SERVICEDESK.SYNC.MAX_AGE}` | `15m` | Longest acceptable time since the last successful run of the sync. |
| `{$SERVICEDESK.SYNC.FAILURES}` | `2` | Consecutive failed runs of the sync from which the trigger fires. |
| `{$SERVICEDESK.UNACKED.MAX}` | `5` | Problems left unacknowledged after a run above which the warning trigger fires. |
| `{$SERVICEDESK.UNMATCHED.MAX}` | `0` | Problems on hosts missing from the CMDB above which the information trigger fires. |
| `{$SERVICEDESK.STORM.MIN}` | `10` | Problems tracked at the same time from which the fold ratio is judged. |
| `{$SERVICEDESK.FOLD.MIN}` | `3` | Fold ratio (problems per incident) under which a storm counts as not folded. |
| `{$SERVICEDESK.INCIDENT.MAX_AGE}` | `7d` | Age of the oldest open incident above which the information trigger fires. |
| `{$SERVICEDESK.ROOT.INCIDENTS.MAX}` | `3` | Open incidents on one root cause candidate above which the warning trigger fires. |

Where the two fold defaults come from: in the demo storm of servicedesk-agent, one database outage raises 12 problems on 5 servers. Folded, they sit on 1 incident (ratio 12). With the folding switched off they sit on 5 incidents (ratio 2.4). A limit of 3 separates the two. Your servers carry a different number of checks each, so read your own ratio on a quiet day before trusting the default.

## Items

All items except the first are dependent items of `servicedesk.metrics.get`.

| Name | Key | JSONPath | Description |
|---|---|---|---|
| Pipeline: Get metrics | `servicedesk.metrics.get` | | HTTP agent, text, not stored. The JSON document of the endpoint. |
| Sync: Time since the last run | `servicedesk.sync.last_run_age` | `$.sync.last_run_age_seconds` | Seconds since the last run started, failed or not. -1 when no run is recorded. |
| Sync: Time since the last successful run | `servicedesk.sync.last_success_age` | `$.sync.last_success_age_seconds` | Seconds since the last run without error started. -1 when no run has succeeded yet. |
| Sync: Duration of the last run | `servicedesk.sync.duration` | `$.sync.last_duration_seconds` | Wall time of the last run, failed or not. |
| Sync: Result of the last run | `servicedesk.sync.error` | `$.sync.last_error` | 0 OK, 1 Failed (value map). A run whose acknowledgements were refused counts as failed. |
| Sync: Error of the last run | `servicedesk.sync.error_message` | `$.sync.last_error_message` | Text. The error message of the last run, empty when it succeeded. The endpoint cuts it at 500 characters, which a character item (255) would not hold. |
| Sync: Consecutive failed runs | `servicedesk.sync.failures` | `$.sync.consecutive_failures` | Failed runs since the last successful one. |
| Sync: Open problems listed by Zabbix | `servicedesk.sync.problems_seen` | `$.sync.problems_seen` | Open problems that `problem.get` returned to the last run, suppressed ones included. |
| Sync: Problems taken by the last run | `servicedesk.sync.problems_in` | `$.sync.problems_in` | Problems the last run turned into incident work. 0 when everything was tracked already. |
| Sync: Incidents created by the last run | `servicedesk.sync.incidents_created` | `$.sync.incidents_created` | Incidents the last run opened. |
| Sync: Incidents updated by the last run | `servicedesk.sync.incidents_updated` | `$.sync.incidents_updated` | Open incidents that got a work note from the last run. |
| Sync: Problems folded by the last run | `servicedesk.sync.problems_folded` | `$.sync.problems_folded` | Problems attached as symptoms to the incident of a probable root cause. |
| Sync: Problems acknowledged by the last run | `servicedesk.sync.problems_acknowledged` | `$.sync.problems_acknowledged` | Problems acknowledged in Zabbix with their incident number. |
| Sync: Problems left unacknowledged | `servicedesk.sync.problems_unacknowledged` | `$.sync.problems_unacknowledged` | Problems the last run could take that carried no acknowledgement after it. Problems on hosts missing from the CMDB are never acknowledged and stay in this count. Suppressed problems and the problems of this template are not counted. |
| Sync: Failed acknowledgement calls in the last run | `servicedesk.sync.acknowledgements_failed` | `$.sync.acknowledgements_failed` | Incidents whose problems could not be acknowledged in Zabbix. |
| Sync: Problems on hosts missing from the CMDB | `servicedesk.sync.problems_unmatched` | `$.sync.problems_unmatched` | Problems whose host is not a configuration item. No incident is opened for them. |
| Sync: Checks cleared by the last run | `servicedesk.sync.checks_cleared` | `$.sync.checks_cleared` | Tracked checks that Zabbix no longer listed and that the last run marked as cleared. |
| Pipeline: Problems tracked by open incidents | `servicedesk.problems.tracked` | `$.pipeline.problems_tracked` | Zabbix problems that still fire and are attached to an open incident. |
| Pipeline: Open incidents that track problems | `servicedesk.incidents.tracking` | `$.pipeline.incidents_tracking` | Open incidents with at least one Zabbix problem that still fires. |
| Pipeline: Fold ratio | `servicedesk.fold.ratio` | `$.pipeline.fold_ratio` | Problems tracked divided by the incidents that track them. 0 when nothing is tracked. |
| Incidents: Open | `servicedesk.incidents.open` | `$.incidents.open` | Open incidents (New, In Progress, On Hold), whoever opened them. |
| Incidents: Open with priority 1 | `servicedesk.incidents.p1` | `$.incidents.p1` | Critical. |
| Incidents: Open with priority 2 | `servicedesk.incidents.p2` | `$.incidents.p2` | High. |
| Incidents: Open with priority 3 | `servicedesk.incidents.p3` | `$.incidents.p3` | Moderate. |
| Incidents: Open with priority 4 | `servicedesk.incidents.p4` | `$.incidents.p4` | Low. |
| Incidents: Age of the oldest open incident | `servicedesk.incidents.oldest_age` | `$.incidents.oldest_open_age_seconds` | Seconds since the oldest open incident was opened. -1 when no incident is open. |

The counts of "the last run" are those of the last run that produced counts. After a run that failed before it could read Zabbix, they stay at the values of the last good run, and the three items on the result say that the picture is old.

Every dependent item keeps 7 days of history and the default trends. Thirteen of them only store a value when it changes, and at least once an hour ("Discard unchanged with heartbeat", 1h): the four priorities, the number of servers behind each root cause candidate, and eight counts of the last run (problems listed, taken, folded and acknowledged, incidents created and updated, failed acknowledgement calls, checks cleared). No item that a trigger reads is among them. Zabbix computes a trigger again when a value comes in, so on such an item a changed limit would wait for the heartbeat, and `nodata()` on the time since the last run needs a value at every poll.

The "Pipeline" and "Incidents" items are not taken from the last run. The endpoint counts them in the incident database at each request, so they move when a person resolves an incident between two runs.

## Triggers

| Name | Severity | Expression | Depends on |
|---|---|---|---|
| Pipeline: Metrics endpoint is not answering | High | `nodata(servicedesk.sync.last_run_age,{$SERVICEDESK.NODATA})=1` | |
| Pipeline: Sync is failing | High | `last(servicedesk.sync.failures)>={$SERVICEDESK.SYNC.FAILURES}` | |
| Pipeline: No successful sync for more than {$SERVICEDESK.SYNC.MAX_AGE} | High | `last(servicedesk.sync.last_success_age)>{$SERVICEDESK.SYNC.MAX_AGE}` | Pipeline: Sync is failing |
| Pipeline: No successful sync recorded yet | Warning | `last(servicedesk.sync.last_success_age)<0` | Pipeline: Sync is failing |
| Pipeline: More than {$SERVICEDESK.UNACKED.MAX} problems left unacknowledged | Warning | `last(servicedesk.sync.problems_unacknowledged)>{$SERVICEDESK.UNACKED.MAX}` | Pipeline: Sync is failing |
| Pipeline: Storm is not being folded | Warning | `last(servicedesk.problems.tracked)>={$SERVICEDESK.STORM.MIN} and last(servicedesk.fold.ratio)<{$SERVICEDESK.FOLD.MIN} and last(servicedesk.fold.ratio)>0` | |
| Pipeline: Problems on hosts missing from the CMDB | Information | `last(servicedesk.sync.problems_unmatched)>{$SERVICEDESK.UNMATCHED.MAX}` | |
| Pipeline: Oldest open incident is older than {$SERVICEDESK.INCIDENT.MAX_AGE} | Information | `last(servicedesk.incidents.oldest_age)>{$SERVICEDESK.INCIDENT.MAX_AGE}` | |

How to read them:

- "Sync is failing" is the cause, "No successful sync for more than ..." its consequence, hence the dependency. A sync that runs and fails shows the first one only, with the message in the item "Sync: Error of the last run". When the second one fires alone, the sync works but nobody starts it: look at the scheduler.
- "Storm is not being folded" means many problems on almost as many incidents. Either the servers are unrelated, or the dependency table of the CMDB does not hold what links them, or the sync runs with `--no-fold`. The ratio 0 stands for "nothing tracked" and is left out of the expression: the count and the ratio are two items, and a storm that starts from nothing could otherwise be judged on the new count and the old ratio.
- "Metrics endpoint is not answering" also fires when the endpoint answers an error (a missing database file, for example), because the master item is then not supported and the dependent items get no value. The other triggers keep their last state until it is back, so while it fires the state of the sync is unknown. The endpoint runs next to the sync, and what stops one often stops the other: treat it as a sync that is down. That is why it is High.
- "More than ... problems left unacknowledged" opens above the limit and closes under it (recovery expression `last(...)<{$SERVICEDESK.UNACKED.MAX} or last(...)=0`), not at it, so a count that moves by one around the limit does not open and close a problem each time. The trigger prototype on the open incidents of a root cause candidate works the same way.
- The two information triggers are work for a person, not outages: complete the CMDB, close or chase an old incident. The pipeline never closes an incident itself.
- On a new Zabbix, "Problems on hosts missing from the CMDB" fires soon: the built-in host "Zabbix server" is not in the CMDB and raises "Zabbix agent is not available" when no agent runs next to it. A host that is monitored on purpose without a CMDB entry needs a row in the CMDB, or a higher `{$SERVICEDESK.UNMATCHED.MAX}`.

## Discovery

| Rule | Key | Source |
|---|---|---|
| Root cause candidates discovery | `servicedesk.roots.discovery` | Dependent item, `$.roots`, `{#CI}` from `$.ci`, checked on every poll and sent on at least once an hour when unchanged. |

A root cause candidate is a server that at least two other servers depend on in the CMDB, directly or through another server. Those are the only servers the folding rule can name, so the list is stable: it changes when the CMDB changes, not when a storm starts.

| Item prototype | Key | Description |
|---|---|---|
| Root [{#CI}]: Servers that depend on it | `servicedesk.root.dependents[{#CI}]` | Servers that depend on {#CI} in the CMDB. |
| Root [{#CI}]: Open incidents | `servicedesk.root.incidents[{#CI}]` | Open incidents on {#CI}. |
| Root [{#CI}]: Own problems tracked | `servicedesk.root.problems_own[{#CI}]` | Problems of {#CI} itself that still fire on an open incident of {#CI}. |
| Root [{#CI}]: Problems folded as symptoms | `servicedesk.root.problems_folded[{#CI}]` | Problems of the servers that depend on {#CI}, attached as symptoms to an open incident of {#CI}. |

| Trigger prototype | Severity | Expression |
|---|---|---|
| Root [{#CI}]: Storm folded on this server | Information | `last(servicedesk.root.problems_folded[{#CI}])>0` |
| Root [{#CI}]: More than {$SERVICEDESK.ROOT.INCIDENTS.MAX} open incidents | Warning | `last(servicedesk.root.incidents[{#CI}])>{$SERVICEDESK.ROOT.INCIDENTS.MAX}`, closes under the limit |

"Storm folded on this server" says where to look first. It is a dependency rule read from the CMDB, not a diagnosis.

## Dashboard and graphs

The host dashboard "Pipeline: Overview" has six item widgets (last successful sync, result of the last sync, fold ratio, problems tracked, problems left unacknowledged, open incidents) and two graph widgets on the graphs "Pipeline: Problems and the incidents that track them" and "Pipeline: Fold ratio".

## The document

Shortened, as the endpoint gave it 21 seconds after a sync that met the demo storm on Zabbix 8.0.1. Zabbix listed 15 problems: the 12 of the storm, 1 on the built-in host "Zabbix server", which is missing from the CMDB, and 2 of this template, which the sync leaves alone.

```json
{
  "schema": 1,
  "sync": {"last_run_age_seconds": 21.3, "last_success_age_seconds": 21.3, "last_duration_seconds": 0.099,
           "last_error": 0, "last_error_message": "", "consecutive_failures": 0,
           "problems_seen": 15, "problems_in": 13, "incidents_created": 1, "problems_folded": 10,
           "problems_acknowledged": 12, "problems_unacknowledged": 1, "problems_unmatched": 1},
  "pipeline": {"problems_tracked": 12, "incidents_tracking": 1, "fold_ratio": 12.0},
  "incidents": {"open": 8, "p1": 2, "p2": 1, "p3": 3, "p4": 2, "oldest_open_age_seconds": 6638389.2},
  "roots": [{"ci": "db-prod-01", "dependents": 5, "open_incidents": 2, "problems_own": 2, "problems_folded": 10}]
}
```

No value is ever null, so a dependent item never becomes unsupported because of a missing number: an age that does not exist yet is -1, the fold ratio is 0 when nothing is tracked.

When the document cannot be built, the endpoint answers a 500 with the reason, for example `{"error": "cannot read the incident database: no incident database at /path/snow.db"}`. The master item is then not supported and "Metrics endpoint is not answering" fires after `{$SERVICEDESK.NODATA}`.

## Tested versions

Tested on 25 December 2026 with the official container images, a PostgreSQL 16 database and servicedesk-agent on the same machine. Each session started from a new Zabbix database, so the import is a first import.

- Zabbix 7.0.33: the file imports through `configuration.import`. An export of the imported template is identical to the file, apart from the two empty lines of the description, which Zabbix writes with eight spaces.
- Zabbix 8.0.1: the same file imports. Read back from that server it is an 8.0 export (`version: '8.0'`, no `delay` on dependent items), so it was not compared line by line.

Seen on both versions, with this file as it is now:

- The 30 items of the test host held a value (26 from the template, 4 discovered for the one root cause candidate of the demo data) and the discovery rule was supported.
- Each of the 10 triggers was in the problem state after its cause was provoked: a database nobody synced yet, a storm with and without folding, a sync with a wrong API token, a sync nobody starts, an endpoint that is stopped. Nine of them were also seen in the normal state. The one on the oldest open incident was in the problem state from start to end, because the demo data holds incidents opened in October.
- The dependency: with "Sync is failing" in the problem state and the last good run older than the limit, "No successful sync for more than 30s" stayed quiet.
- The limit that closes under the line: with 2 open incidents on the root cause candidate, "More than 1 open incidents" was in the problem state, it stayed there with the limit raised to 2, and closed with the limit at 3.
- `{$SERVICEDESK.UNMATCHED.MAX}` raised from 0 to 1 with one problem on a host missing from the CMDB: the trigger closed.
- The thirteen items that discard unchanged values held their value while the others got a new one at each poll, and they took a new value when it changed (the problems listed by Zabbix went from 3 to 16 with the storm on 8.0.1).
- A sync started through the MCP tool `sync_zabbix_problems` was seen by the template like one from the command line: time since the last successful run 4.2 seconds (8.0.1) and 5.5 seconds (7.0.33) at the next check.
- The error message is a text item: the message of a wrong token was stored whole. It is 86 characters long, so the 255 characters of a character item were never put to the test.

For these tests the limits were moved on the host (30 seconds in place of 15 minutes, for example) and the endpoint was polled every 10 seconds.

The console output of both sessions and the script that drives them are in servicedesk-agent: `deploy/zabbix/demo-output-template.txt`, `deploy/zabbix/demo-output-template-7.0.txt` and `deploy/zabbix/template_check.py`.

Not tested:

- Zabbix 7.4.
- The dashboard in a browser. Zabbix imported it and the API lists its eight widgets with their items and graphs resolved, but I have not looked at the rendered page, so the sizes of the widgets are a first guess.
- A Zabbix proxy between the server and the endpoint.
- More than one root cause candidate. The demo CMDB has one.
- Days of running. Each session lasted about eight minutes, so nothing is known about the size of 7 days of history, about the hourly heartbeat of the discovery rule and of the thirteen items, or about the housekeeper.
- "Storm is not being folded" opening for a moment at the start of a folded storm. The `>0` in its expression is there by reasoning: I never saw that false problem, with or without it.
- A limit that a count crosses back and forth. The recovery expressions were checked by moving the limit, not the count.

## Licence

MIT, like the rest of this repository.

## Author

Sitraka FORLER
