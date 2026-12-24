"""The evaluation scores of README.md are the scores of the result files the runner wrote."""

import os
import re

from evals import readme


def result(case_id, passed, seconds, run=1, category="zabbix", failures=(), tools=("list_zabbix_problems",)):
    return {"id": case_id, "category": category, "prompt": f"Request {case_id}", "passed": passed,
            "quota_error": False, "failures": list(failures), "tools_called": list(tools), "seconds": seconds,
            "run": run}


ONE_RUN = [
    result(1, True, 10.0, category="read"), result(2, True, 30.0, category="read"),
    result(7, False, 50.0, category="write", failures=["must not call a|b", "answer lacks 'x'"], tools=()),
]
THREE_RUNS = [result(21, True, 10.0, 1), result(22, False, 30.0, 1, failures=["answer lacks 'x'"]),
              result(21, True, 14.0, 2), result(22, True, 20.0, 2),
              result(21, True, 12.0, 3), result(22, False, 40.0, 3, failures=["answer lacks 'x'"])]


def test_categories_gives_passes_and_durations_with_a_total():
    assert readme.categories(ONE_RUN).splitlines() == [
        "| Category | Passed | Median s | Longest s |", "|---|---|---|---|",
        "| read | 2/2 | 20.0 | 30.0 |", "| write | 0/1 | 50.0 | 50.0 |", "| **Total** | 2/3 | 30.0 | 50.0 |"]


def test_failed_lists_only_the_failures_and_keeps_the_table_whole():
    assert readme.failed(ONE_RUN).splitlines()[2:] == ["| 7 | write | - | 50.0 | must not call a/b; answer lacks 'x' |"]
    assert readme.failed(ONE_RUN[:2]) == "No case failed.\n"
    assert len(readme.cell("word " * 100)) == 160 and readme.cell("a\n b") == "a b"


def test_cases_gives_passes_over_the_runs_and_the_passes_of_each_run():
    lines = readme.cases(THREE_RUNS).splitlines()
    assert lines[2:4] == ["| 21 | Request 21 | 3/3 | 10.0 | 12.0 | 14.0 |", "| 22 | Request 22 | 1/3 | 20.0 | 30.0 | 40.0 |"]
    assert lines[-1] == "Passes per run: 1, 2, 1 of 2. The 6 case runs took 2 minutes in all."


def test_sync_replaces_what_is_between_the_marks_and_nothing_else(monkeypatch):
    monkeypatch.setattr(readme, "load", lambda path: ONE_RUN)
    page = "Before.\n\n<!-- evals: some/file.json categories -->\n| old |\n<!-- end -->\n\nAfter | this | stays.\n"
    fresh = readme.sync(page)
    assert fresh.startswith("Before.\n\n<!-- evals: some/file.json categories -->\n\n| Category | Passed |")
    assert fresh.endswith("| **Total** | 2/3 | 30.0 | 50.0 |\n\n<!-- end -->\n\nAfter | this | stays.\n")
    assert readme.sync(fresh) == fresh


def test_the_readme_scores_are_the_scores_of_the_result_files():
    with open(os.path.join(readme.ROOT, "README.md")) as f:
        page = f.read()
    marks = re.findall(r"<!-- evals: (\S+) (\w+) -->", page)
    assert marks and all(os.path.exists(os.path.join(readme.ROOT, path)) for path, _ in marks)
    assert {kind for _, kind in marks} >= {"categories", "cases"}
    assert readme.sync(page) == page, "run: uv run python -m evals.readme"
