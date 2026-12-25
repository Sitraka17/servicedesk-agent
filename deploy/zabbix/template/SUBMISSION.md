# Proposing the template to zabbix/community-templates

Nothing has been submitted. This file is the checklist and the text for the day I do it myself.

The target is the public repository https://github.com/zabbix/community-templates (default branch `main`). What I read there on 25 December 2026:

- Its README asks to read the template guidelines (https://www.zabbix.com/documentation/guidelines/en/thosts/community_templates), to open a pull request "with a template for the correct version" and to be ready to discuss it.
- A template lives in `<Category>/<Subcategory>/template_<name>/<Zabbix version>/` with one template file and a `README.md`. Some add a `files/` folder.
- Two merged pull requests I looked at (912, Authentik by HTTP, and 917, Veeam) add files in the template folder only. Neither touches the index in the README of the repository. I did not check how that index is updated.
- A workflow (`.github/workflows/review_pr.yaml`) runs on pull requests. I did not read what it checks. `tests/test_pipeline_template.py` checks the rules I know of: folder and file names, the export version equal to the folder name, 47 uuids in version 4 form and used once, the stock group with its own uuid, no licence wording in the two files.

## Before anything else

1. Merge the branch `zabbix-template` into `main` of servicedesk-agent and push it. The template README links to the public repository and names `python -m zabbix_mcp.pipeline --serve`, `deploy/zabbix/template_check.py` and the two captures. Until `main` is public with them, setup step 1 of the README names a command that the public repository does not have.
2. Check on GitHub that the offline tests pass there (they have only run on my laptop since the pipeline metrics were added).
3. Decide on the name for good. After a submission, the template name, the keys (`servicedesk.*`), the macros (`{$SERVICEDESK.*}`) and the uuids must not change: Zabbix matches an update to an installed template by them.
4. Read the guidelines page once more against the README of the template. I wrote the README from the rules quoted in my notes, not with the page open.

## Steps

```bash
# 1. Fork zabbix/community-templates on GitHub, then:
git clone https://github.com/<your-account>/community-templates.git
cd community-templates
git checkout -b servicedesk-agent-by-http

# 2. Copy the folder as it is (one YAML and one README.md, nothing else)
mkdir -p Applications/Monitoring_System
cp -R ../servicedesk-agent/deploy/zabbix/template/template_servicedesk_agent_by_http Applications/Monitoring_System/

# 3. Look at what will be proposed: exactly two new files
git add Applications/Monitoring_System/template_servicedesk_agent_by_http
git status --short

# 4. Commit, push, and open the pull request against zabbix/community-templates main
git commit -m "Add Servicedesk agent by HTTP template for Zabbix 7.0"
git push -u origin servicedesk-agent-by-http
```

The category is a proposal. `Applications/Monitoring_System` holds templates for software that sits next to a monitoring system (`template_outagedeck_by_http`, `template_get_nagiostats`). `Applications/Others` would do as well, and the maintainers may ask to move it.

One thing to change in the copy, not here: the last section of the template README says "MIT, like the rest of this repository", which is true in servicedesk-agent and wrong in theirs. In the copy, remove the "Licence" section, or write that the template follows the licence of the community repository.

## Pull request

Title:

```
Add Servicedesk agent by HTTP template for Zabbix 7.0
```

Text:

```
This adds a template for Zabbix 7.0 that watches servicedesk-agent
(https://github.com/Sitraka17/servicedesk-agent), a small pipeline that turns
Zabbix problems into incidents: it reads the open problems through the API,
opens or updates incidents, folds a storm of problems into one incident on its
probable root cause, and acknowledges each problem with the incident number.

Such a pipeline fails quietly: when the sync stops, Zabbix keeps showing
problems and nobody gets a ticket. The template makes Zabbix watch it.

What is in it
- 1 HTTP agent item on a JSON document (GET /metrics.json), 25 dependent
  items with JSONPath, history 7d
- 1 discovery rule (root cause candidates) with 4 item prototypes and
  2 trigger prototypes
- 8 triggers: endpoint not answering, sync failing, no successful sync for too
  long, no sync recorded yet, problems left unacknowledged, a storm that is
  not folded, problems on hosts missing from the CMDB, an old open incident
- 11 macros, all with a description, 1 value map, 2 graphs, 1 host dashboard
- No agent, no script, no external check

Tested
- Zabbix 7.0.33 and 8.0.1, official container images, PostgreSQL 16, on
  25 December 2026
- The file imports through configuration.import into a new installation on
  both. Exported again from 7.0.33 it is the same file, apart from trailing
  spaces on two empty lines of the description.
- All 30 items of the test host held a value, and each of the 10 triggers was
  seen in the problem state by provoking its cause (thresholds lowered on the
  host for the time limits). The console output of both sessions is in the
  repository of the project, under deploy/zabbix/.

Not tested
- Zabbix 7.4, a Zabbix proxy, more than one discovered root cause candidate
- The dashboard in a browser: it imports and the API lists its eight widgets,
  I have not looked at the rendered page
- Anything longer than a session of about eight minutes

About the project: servicedesk-agent is a personal project with invented data.
Its incident store is a small SQLite database that stands in for a ticketing
tool, so the template is of use to people who run that pipeline, and as a
worked example of a JSON health endpoint read with one master item, dependent
items and discovery.

I am the author of the template and of the project, and I will answer
questions and fix what the review finds.
```

Check the numbers of that text against the template README on the day of the submission. If a later session adds Zabbix 7.4 or the dashboard in a browser, move the line from "Not tested" to "Tested".

## If they ask for a Zabbix 8.0 folder

The `7.0` folder holds an export of version 7.0, which 8.0.1 imports. A folder `8.0` needs a file exported from an 8.0 server (`version: '8.0'`). I have not made one. `uv run python -m deploy.zabbix.template_check --no-import --export out.yaml` against the 8.0.1 demo writes it.
