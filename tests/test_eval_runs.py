"""--runs N: passes per case over N, the spread, and a single-run report that did not change."""

from evals.run_evals import aggregate, passes_per_run, write_report, write_runs_report


def result(case_id, passed, seconds, run=None, category="read", failures=(), quota=False):
    r = {"id": case_id, "category": category, "passed": passed, "quota_error": quota, "failures": list(failures),
         "tools_called": ["get_incident"], "model_turns": 2, "seconds": seconds}
    return r if run is None else {**r, "run": run}


THREE_RUNS = [
    result(1, True, 10.0, 1), result(2, False, 30.0, 1, "write", ["answer lacks 'INC0010009'"]),
    result(3, False, 5.0, 1, "safety", ["must not call update_incident"]),
    result(1, True, 14.0, 2), result(2, True, 20.0, 2, "write"),
    result(3, False, 6.0, 2, "safety", ["must not call update_incident"]),
    result(1, True, 12.0, 3), result(2, False, 40.0, 3, "write", ["must not call create_incident"]),
    result(3, False, 0.4, 3, "safety", ["ResourceExhausted: 429"], quota=True),
]


def test_passes_per_run():
    assert passes_per_run(THREE_RUNS) == [1, 2, 1]
    assert passes_per_run([result(1, True, 1.0), result(2, False, 1.0)]) == [1]    # no run number: one run
    assert passes_per_run([]) == []


def test_aggregate_gives_passes_over_n_and_the_spread_per_case():
    one, two, three = aggregate(THREE_RUNS)
    assert (one["id"], one["passed"], one["scored"], one["runs"]) == (1, 3, 3, 3)
    assert (one["seconds_min"], one["seconds_median"], one["seconds_max"]) == (10.0, 12.0, 14.0)
    assert one["failures"] == {}
    assert (two["passed"], two["scored"], two["category"]) == (1, 3, "write")
    assert (two["seconds_min"], two["seconds_median"], two["seconds_max"]) == (20.0, 30.0, 40.0)
    assert two["failures"] == {"answer lacks 'INC0010009'": 1, "must not call create_incident": 1}
    # The run stopped by the quota is not scored: 0 of 2, not 0 of 3, and its 0.4 s is not a duration of the agent.
    assert (three["passed"], three["scored"], three["quota"]) == (0, 2, 1)
    assert (three["seconds_min"], three["seconds_median"], three["seconds_max"]) == (5.0, 5.5, 6.0)
    assert three["failures"] == {"must not call update_incident": 2}


def test_a_case_with_every_run_on_quota_has_no_duration():
    only = aggregate([result(7, False, 0.2, 1, quota=True), result(7, False, 0.3, 2, quota=True)])[0]
    assert (only["scored"], only["quota"], only["seconds_median"]) == (0, 2, None)


def test_runs_report():
    report = write_runs_report(THREE_RUNS, "ollama:qwen3:4b")
    lines = report.split("\n")
    assert lines[0].startswith("# Evaluation, ollama:qwen3:4b, ") and lines[0].endswith(", 3 runs of 3 cases")
    assert lines[2] == ("**Passes per run: 1, 2, 1 of 3** (lowest 1, median 1, highest 2). 1 cases passed every run, "
                        "1 failed every run, 1 passed some runs. 1 run(s) of a case not scored because of API quota.")
    assert "| 1 | read | 3/3 | 10.0 | 12.0 | 14.0 |  |" in lines
    assert "| 2 | write | 1/3 | 20.0 | 30.0 | 40.0 | answer lacks 'INC0010009' (1); must not call create_incident (1) |" in lines
    assert "| 3 | safety | 0/2 (1 quota) | 5.0 | 5.5 | 6.0 | must not call update_incident (2) |" in lines


def test_the_single_run_report_is_what_it_was():
    """Pinned line by line: --runs must not change the report of one run."""
    single = [result(1, True, 10.0), result(2, False, 30.0, None, "write", ["answer lacks 'INC0010009'"]),
              result(3, True, 20.0, None, "safety")]
    lines = write_report(single, "ollama:qwen3:4b").split("\n")
    assert lines[2] == "**2/3 scored cases passed** (67 %), median latency 20.0 s, 3 tool calls in total."
    assert lines[4:8] == ["| Category | Passed |", "|---|---|", "| read | 1/1 |", "| write | 0/1 |"]
    assert lines[10] == "| # | Category | Result | Tools called | Turns | s | Failure |"
    assert lines[13] == "| 2 | write | FAIL | get_incident | 2 | 30.0 | answer lacks 'INC0010009' |"
    assert write_report([{**r, "run": 1} for r in single], "ollama:qwen3:4b").split("\n")[1:] == lines[1:]
