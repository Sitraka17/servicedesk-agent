"""The Zabbix template of deploy/zabbix/template, checked against the document it reads, and its check script.

Nothing here talks to a Zabbix. That the file imports and what its triggers do on a real server is in
deploy/zabbix/demo-output-template.txt.
"""

import os
import re

import pytest
import yaml

from deploy.zabbix import template_check
from servicenow_mcp import store
from zabbix_mcp import pipeline, sync

NAME = "Servicedesk agent by HTTP"
FOLDER = os.path.dirname(os.path.dirname(template_check.TEMPLATE_FILE))
PROTOTYPE_PATH = re.compile(r"^\$\.roots\[\?\(@\.ci=='\{#CI\}'\)\]\.(\w+)\.first\(\)$")
MACRO = re.compile(r"\{\$[A-Z0-9_.]+\}")


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("SNOW_DB", str(tmp_path / "snow.db"))
    store.reset()


@pytest.fixture(scope="module")
def export():
    with open(template_check.TEMPLATE_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f)["zabbix_export"]


@pytest.fixture(scope="module")
def template(export):
    assert len(export["templates"]) == 1
    return export["templates"][0]


def walk(node):
    yield node
    for child in (node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()):
        yield from walk(child)


def follow(doc, path: str):
    """A plain JSONPath like $.sync.last_error. Raises KeyError when the document has no such value."""
    assert path.startswith("$."), path
    for part in path[2:].split("."):
        doc = doc[part]
    return doc


def all_triggers(export, template):
    rule = template["discovery_rules"][0]
    return (export["triggers"] + [t for i in template["items"] for t in i.get("triggers", [])]
            + [t for p in rule["item_prototypes"] for t in p.get("trigger_prototypes", [])])


# the layout the community repository asks for

def test_the_folder_and_file_names_follow_the_community_rules():
    folder_rule = re.compile(r"^template_[.a-zA-Z0-9()_-]+$")
    file_rule = re.compile(r"^template_[.a-zA-Z0-9()_-]+\.(yaml|json|xml)$")
    assert folder_rule.match(os.path.basename(FOLDER))
    assert sorted(os.listdir(FOLDER)) == ["7.0"]
    files = sorted(os.listdir(os.path.join(FOLDER, "7.0")))
    assert files == ["README.md", os.path.basename(FOLDER) + ".yaml"]  # one template file, one README, nothing else
    assert file_rule.match(files[1])


def test_the_export_version_is_the_folder_name(export):
    assert export["version"] == "7.0"


def test_every_uuid_is_a_uuid4_without_hyphens_and_used_once(export):
    uuids = [n["uuid"] for n in walk(export) if isinstance(n, dict) and "uuid" in n]
    assert len(uuids) == 47 and len(set(uuids)) == len(uuids)
    for u in uuids:
        # What validateUuid of the Zabbix frontend accepts: 32 hex characters, version 4, variant 10.
        assert re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", u), u


def test_the_group_is_the_one_zabbix_ships_with_its_own_uuid(export, template):
    assert export["template_groups"] == [{"uuid": "a571c0d144b14fd4a87a9d9b2aa9fcd6", "name": "Templates/Applications"}]
    assert template["groups"] == [{"name": "Templates/Applications"}]


def test_name_author_and_tags(template):
    assert template["template"] == template["name"] == NAME == template_check.TEMPLATE_NAME
    assert "Author: Sitraka FORLER." in template["description"]
    assert template["vendor"] == {"name": "Sitraka FORLER", "version": "7.0-1"}
    # The sync recognises the problems of this template by that tag and leaves them alone.
    assert {"tag": sync.OWN_TAG[0], "value": sync.OWN_TAG[1]} in template["tags"]


def test_no_licence_words_that_the_community_check_refuses():
    refused = re.compile(r"GNU General Public|GPLv[23]|Apache License, Version|Mozilla Public|Creative Commons|CC-BY"
                         r"|Eclipse Public|SPDX", re.I)
    for name in os.listdir(os.path.join(FOLDER, "7.0")):
        with open(os.path.join(FOLDER, "7.0", name), encoding="utf-8") as f:
            text = f.read()
        assert not refused.search(text), name
        assert "\u2014" not in text, name


# the items against the document of the endpoint

def test_one_http_agent_item_and_everything_else_depends_on_it(template):
    masters = [i for i in template["items"] if i["type"] == "HTTP_AGENT"]
    assert [m["key"] for m in masters] == ["servicedesk.metrics.get"]
    assert masters[0]["url"] == "{$SERVICEDESK.URL}" and masters[0]["delay"] == "{$SERVICEDESK.INTERVAL}"
    assert masters[0]["history"] == "0"
    others = [i for i in template["items"] if i["type"] != "HTTP_AGENT"]
    assert len(others) == 25
    assert all(i["type"] == "DEPENDENT" and i["master_item"] == {"key": "servicedesk.metrics.get"} for i in others)


def test_every_item_reads_a_value_that_the_document_has(template):
    doc = pipeline.collect()
    seen = set()
    for item in template["items"]:
        if item["type"] != "DEPENDENT":
            continue
        step, *more = item["preprocessing"]
        assert step["type"] == "JSONPATH" and [m["type"] for m in more] in ([], ["DISCARD_UNCHANGED_HEARTBEAT"])
        value = follow(doc, step["parameters"][0])   # KeyError: the template asks for something the endpoint lost
        wanted = str if item.get("value_type") == "TEXT" else (int, float)
        assert isinstance(value, wanted) and not isinstance(value, bool), item["key"]
        if isinstance(value, float):
            assert item.get("value_type") == "FLOAT", item["key"]  # an unsigned item would refuse 2.4 or -1
        seen.add(step["parameters"][0])
    # And the other way round: no number of the document without an item, except the ones named here.
    numbers = {f"$.{group}.{key}" for group in ("sync", "pipeline", "incidents") for key in doc[group]}
    assert numbers - seen == {"$.sync.runs_recorded"}


def test_the_discovery_rule_and_its_prototypes_read_the_roots(template):
    (rule,) = template["discovery_rules"]
    assert rule["type"] == "DEPENDENT" and rule["master_item"] == {"key": "servicedesk.metrics.get"}
    assert rule["preprocessing"][0] == {"type": "JSONPATH", "parameters": ["$.roots"]}
    assert rule["lld_macro_paths"] == [{"lld_macro": "{#CI}", "path": "$.ci"}]
    root = pipeline.collect()["roots"][0]
    fields = set()
    for proto in rule["item_prototypes"]:
        assert proto["key"].endswith("[{#CI}]") and "{#CI}" in proto["name"]
        field = PROTOTYPE_PATH.match(proto["preprocessing"][0]["parameters"][0]).group(1)
        assert isinstance(root[field], int)
        fields.add(field)
    assert fields == set(root) - {"ci"}


def test_the_error_message_is_a_text_item_because_a_character_item_stops_at_255(template):
    (item,) = [i for i in template["items"] if i["key"] == "servicedesk.sync.error_message"]
    assert item["value_type"] == "TEXT" and item["trends"] == "0"
    assert pipeline.ERROR_MAX_CHARS > 255  # what the endpoint may send, and a Zabbix character item would cut


def test_every_dependent_item_keeps_seven_days_of_history(template):
    rule = template["discovery_rules"][0]
    dependents = [i for i in template["items"] if i["type"] == "DEPENDENT"] + rule["item_prototypes"]
    assert len(dependents) == 29 and all(i["history"] == "7d" for i in dependents)
    assert "history" not in rule


def test_only_items_without_a_trigger_discard_unchanged_values(export, template):
    rule = template["discovery_rules"][0]
    everything = template["items"] + rule["item_prototypes"]
    throttled = {i["key"] for i in everything
                 if any(s["type"] == "DISCARD_UNCHANGED_HEARTBEAT" for s in i.get("preprocessing", []))}
    assert throttled == {
        "servicedesk.incidents.p1", "servicedesk.incidents.p2", "servicedesk.incidents.p3", "servicedesk.incidents.p4",
        "servicedesk.sync.problems_seen", "servicedesk.sync.problems_in", "servicedesk.sync.incidents_created",
        "servicedesk.sync.incidents_updated", "servicedesk.sync.problems_folded", "servicedesk.sync.problems_acknowledged",
        "servicedesk.sync.acknowledgements_failed", "servicedesk.sync.checks_cleared", "servicedesk.root.dependents[{#CI}]"}
    for i in everything:
        if i["key"] in throttled:
            assert i["preprocessing"][-1] == {"type": "DISCARD_UNCHANGED_HEARTBEAT", "parameters": ["1h"]}
    # An item that a trigger reads gets a value at every poll. A trigger is computed again when a value
    # comes in, so a changed limit would otherwise wait for the heartbeat, and nodata() would fire.
    in_a_trigger = {key for t in all_triggers(export, template)
                    for text in (t["expression"], t.get("recovery_expression", ""))
                    for _, key in re.findall(r"\(/([^/]+)/([^,)]+(?:\[[^\]]*\])?)", text)}
    assert "servicedesk.sync.last_run_age" in in_a_trigger and len(in_a_trigger) == 10
    assert not throttled & in_a_trigger


# triggers, macros, dashboard

def test_every_macro_that_is_used_is_defined_with_a_description_and_the_other_way_round(export, template):
    defined = {m["macro"] for m in template["macros"]}
    assert all(m.get("description") for m in template["macros"])
    used = set()
    for node in walk({"items": template["items"], "rules": template["discovery_rules"], "top": export["triggers"]}):
        if isinstance(node, str):
            used |= set(MACRO.findall(node))
    assert used == defined
    assert {"{$SERVICEDESK.URL}", "{$SERVICEDESK.SYNC.MAX_AGE}", "{$SERVICEDESK.FOLD.MIN}", "{$SERVICEDESK.UNACKED.MAX}"} <= defined


def test_trigger_expressions_only_name_items_of_this_template(export, template):
    keys = {i["key"] for i in template["items"]} | {
        p["key"] for p in template["discovery_rules"][0]["item_prototypes"]}
    triggers = all_triggers(export, template)
    assert len(triggers) == 10
    for t in triggers:
        named = re.findall(r"\(/([^/]+)/([^,)]+(?:\[[^\]]*\])?)", t["expression"])
        assert named, t["name"]
        named += re.findall(r"\(/([^/]+)/([^,)]+(?:\[[^\]]*\])?)", t.get("recovery_expression", ""))
        for host, key in named:
            assert host == NAME and key in keys, t["expression"]
        assert ("recovery_expression" in t) == (t.get("recovery_mode") == "RECOVERY_EXPRESSION")
        assert t["priority"] in {"INFO", "WARNING", "AVERAGE", "HIGH"} and t["description"]


def trigger(export, template, name):
    (found,) = [t for t in all_triggers(export, template) if t["name"] == name]
    return found


def test_the_storm_trigger_leaves_out_the_ratio_of_nothing_tracked(export, template):
    # 0 is what the endpoint sends when nothing is tracked, and 0 is under any limit.
    assert pipeline.collect()["pipeline"]["fold_ratio"] == 0
    t = trigger(export, template, "Pipeline: Storm is not being folded")
    key = f"last(/{NAME}/servicedesk.fold.ratio)"
    assert t["expression"] == (f"last(/{NAME}/servicedesk.problems.tracked)>={{$SERVICEDESK.STORM.MIN}}"
                               f" and {key}<{{$SERVICEDESK.FOLD.MIN}} and {key}>0")


def test_the_two_count_triggers_close_under_the_limit_not_at_it(export, template):
    for name, key, macro in (
            ("Pipeline: More than {$SERVICEDESK.UNACKED.MAX} problems left unacknowledged",
             "servicedesk.sync.problems_unacknowledged", "{$SERVICEDESK.UNACKED.MAX}"),
            ("Root [{#CI}]: More than {$SERVICEDESK.ROOT.INCIDENTS.MAX} open incidents",
             "servicedesk.root.incidents[{#CI}]", "{$SERVICEDESK.ROOT.INCIDENTS.MAX}")):
        t = trigger(export, template, name)
        value = f"last(/{NAME}/{key})"
        assert t["expression"] == f"{value}>{macro}"
        # "or =0" so that a limit of 0 can close too: nothing is under 0.
        assert t["recovery_expression"] == f"{value}<{macro} or {value}=0"
    others = [t for t in all_triggers(export, template) if "recovery_expression" in t]
    assert len(others) == 2


def test_a_silent_endpoint_is_as_serious_as_a_sync_that_fails(export, template):
    silent = trigger(export, template, "Pipeline: Metrics endpoint is not answering")
    assert silent["priority"] == "HIGH" == trigger(export, template, "Pipeline: Sync is failing")["priority"]
    assert "the state of the sync is unknown" in silent["description"]
    assert silent["expression"] == f"nodata(/{NAME}/servicedesk.sync.last_run_age,{{$SERVICEDESK.NODATA}})=1"


def test_the_limit_for_hosts_missing_from_the_cmdb_is_a_macro(export, template):
    t = trigger(export, template, "Pipeline: Problems on hosts missing from the CMDB")
    assert t["expression"] == f"last(/{NAME}/servicedesk.sync.problems_unmatched)>{{$SERVICEDESK.UNMATCHED.MAX}}"
    assert {m["macro"]: m["value"] for m in template["macros"]}["{$SERVICEDESK.UNMATCHED.MAX}"] == "0"
    assert [m["macro"] for m in template["macros"]] == sorted(m["macro"] for m in template["macros"])
    assert len(template["macros"]) == 11


def test_dependencies_point_to_a_trigger_that_exists_with_the_same_expression(export, template):
    triggers = all_triggers(export, template)
    known = {(t["name"], t["expression"]) for t in triggers}
    dependent = {t["name"]: [(d["name"], d["expression"]) for d in t["dependencies"]]
                 for t in triggers if t.get("dependencies")}
    assert len(dependent) == 3
    for name, deps in dependent.items():
        assert deps and all(d in known for d in deps), name
        assert [d[0] for d in deps] == ["Pipeline: Sync is failing"]


def test_the_default_thresholds_tell_the_folded_storm_from_the_unfolded_one(template):
    # Measured on the demo storm: 12 problems on 1 incident when folded, on 5 incidents with --no-fold (2.4).
    value = {m["macro"]: m["value"] for m in template["macros"]}
    assert 12 >= int(value["{$SERVICEDESK.STORM.MIN}"])
    assert 2.4 < float(value["{$SERVICEDESK.FOLD.MIN}"]) < 12


def test_the_dashboard_only_shows_items_and_graphs_that_exist(export, template):
    keys = {i["key"] for i in template["items"]}
    graphs = {g["name"] for g in export["graphs"]}
    (dashboard,) = template["dashboards"]
    widgets = [w for page in dashboard["pages"] for w in page["widgets"]]
    assert len(widgets) == 8
    references = set()
    for w in widgets:
        by_name = {f["name"]: f["value"] for f in w["fields"]}
        references.add(by_name["reference"])
        target = by_name["itemid.0"] if w["type"] == "item" else by_name["graphid.0"]
        assert target["host"] == NAME
        assert target["key"] in keys if w["type"] == "item" else target["name"] in graphs
        # The grid of Zabbix 7.0 is 72 columns wide: nothing may stick out.
        assert int(w.get("x", 0)) + int(w["width"]) <= 72
    assert len(references) == len(widgets)
    for g in export["graphs"]:
        assert all(gi["item"] == {"host": NAME, "key": gi["item"]["key"]} and gi["item"]["key"] in keys
                   for gi in g["graph_items"])


def test_the_value_map_of_the_result_item_exists(template):
    (valuemap,) = template["valuemaps"]
    assert valuemap["mappings"] == [{"value": "0", "newvalue": "OK"}, {"value": "1", "newvalue": "Failed"}]
    used = {i["valuemap"]["name"] for i in template["items"] if "valuemap" in i}
    assert used == {valuemap["name"]}


def test_the_readme_lists_every_macro_item_and_trigger(export, template):
    with open(os.path.join(FOLDER, "7.0", "README.md"), encoding="utf-8") as f:
        readme = f.read()
    rule = template["discovery_rules"][0]
    names = ([m["macro"] for m in template["macros"]] + [i["name"] for i in template["items"]]
             + [p["name"] for p in rule["item_prototypes"]] + [t["name"] for t in all_triggers(export, template)]
             + [rule["name"], template["dashboards"][0]["name"]])
    missing = [n for n in names if n not in readme]
    assert not missing


def test_the_submission_notes_name_the_folder_and_the_numbers_of_the_template(export, template):
    with open(os.path.join(os.path.dirname(FOLDER), "SUBMISSION.md"), encoding="utf-8") as f:
        notes = f.read()
    assert os.path.basename(FOLDER) in notes and f"Add {NAME} template for Zabbix 7.0" in notes
    assert "Nothing has been submitted" in notes and "\u2014" not in notes
    rule = template["discovery_rules"][0]
    top = len(all_triggers(export, template)) - sum(len(p.get("trigger_prototypes", [])) for p in rule["item_prototypes"])
    for claim in (f"{len(template['items']) - 1} dependent", f"{top} triggers", f"{len(template['macros'])} macros",
                  f"{len(rule['item_prototypes'])} item prototypes", f"{len(export['graphs'])} graphs"):
        assert claim in notes, claim


# the check script, as far as it goes without a Zabbix

def test_macros_from_the_command_line():
    assert template_check.parse_macros(["{$SERVICEDESK.UNACKED.MAX}=0", "{$SERVICEDESK.URL}=http://h:1/m.json?a=b"]) == {
        "{$SERVICEDESK.UNACKED.MAX}": "0", "{$SERVICEDESK.URL}": "http://h:1/m.json?a=b"}
    for bad in ("PIPELINE.URL=x", "{$SERVICEDESK.URL}", "=3"):
        with pytest.raises(ValueError):
            template_check.parse_macros([bad])


def item(name, **over):
    base = {"name": name, "key": name.lower(), "units": "", "value": "1", "clock": 200, "supported": True,
            "error": "", "discovered": False, "master": False, "stored": True, "throttled": False}
    return {**base, **over}


def test_an_item_is_missing_when_it_is_old_or_not_supported_but_not_when_it_is_not_stored():
    rows = [item("fresh"), item("old", clock=50), item("broken", supported=False, error="no such path"),
            item("master", stored=False, clock=0, master=True)]
    assert [i["name"] for i in template_check.missing(rows, since=100)] == ["old", "broken"]


def test_an_item_that_discards_unchanged_values_may_hold_an_old_one_but_must_hold_one():
    rows = [item("same", clock=50, throttled=True), item("never", clock=0, throttled=True),
            item("broken", clock=50, throttled=True, supported=False)]
    assert [i["name"] for i in template_check.missing(rows, since=100)] == ["never", "broken"]
    text = template_check.render(rows, [], [], since=100)
    assert re.search(r"same\s+1  \(unchanged, not stored again\)\n", text) and "NO FRESH VALUE" in text


def test_the_report_names_what_is_wrong():
    rows = [item("Fold ratio", value="2.4"), item("Age", value="56", units="s"), item("Message", value=""),
            item("Old", clock=50), item("Broken", supported=False, error="no such path"),
            item("Get metrics", stored=False, master=True), item("Root [db]: Open incidents", discovered=True)]
    rules = [{"name": "Discovery", "key": "d", "supported": True, "error": ""}]
    states = [
        {"name": "A", "priority": "High", "problem": True, "supported": True, "error": "", "discovered": False,
         "depends_on": []},
        {"name": "B", "priority": "Warning", "problem": False, "supported": True, "error": "", "discovered": False,
         "depends_on": ["A"]},
        {"name": "C", "priority": "Information", "problem": False, "supported": False, "error": "bad expression",
         "discovered": True, "depends_on": []},
    ]
    text = template_check.render(rows, rules, states, since=100)
    assert "Items (7, of which 1 discovered):" in text
    assert re.search(r"Fold ratio\s+2\.4\n", text) and re.search(r"Age\s+56 s\n", text) and re.search(r"Message\s+''\n", text)
    assert re.search(r"Old\s+NO FRESH VALUE\n", text) and re.search(r"Broken\s+NOT SUPPORTED: no such path\n", text)
    assert re.search(r"Get metrics\s+\(master item, not stored\)\n", text)
    assert "Triggers (3, of which 1 in problem state):" in text
    assert "  PROBLEM  High         A\n" in text and "  ok       Warning      B  (depends on: A)\n" in text
    assert "UNKNOWN: bad expression" in text


def test_the_check_script_stops_with_a_sentence_without_a_zabbix(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["template_check"])
    with pytest.raises(SystemExit) as stop:
        template_check.main()
    assert str(stop.value).startswith("ZABBIX_URL is not set")
