"""The tables of README.md are the tables of the result files, and the quoted capture lines are in the capture."""

import re

import pytest

from predict import readme

REPORT = """# A report

## 1. First

| Series | Forecaster | MAE |
|---|---|---|
| disk_used | linear | 0.5 |
| disk_used | chronos | 0.2 |

## 2. Second

Some words.

| Forecaster | Answered |
|---|---|
| linear | 13 |
"""


def test_table_takes_the_rows_of_one_section_as_they_are():
    assert readme.table(REPORT, 2) == "| Forecaster | Answered |\n|---|---|\n| linear | 13 |\n"
    assert readme.table(REPORT, 1).count("\n") == 4
    assert readme.table(REPORT, 1, "chronos") == "| Series | Forecaster | MAE |\n|---|---|---|\n| disk_used | chronos | 0.2 |\n"
    with pytest.raises(ValueError, match="No table 3"):
        readme.table(REPORT, 3)
    with pytest.raises(ValueError, match="no row for chronos"):
        readme.table(REPORT, 2, "chronos")


def test_sync_replaces_what_is_between_the_marks_and_nothing_else(monkeypatch):
    monkeypatch.setattr(readme, "read", lambda path: REPORT)
    page = "Before.\n\n<!-- table: some/file.md 2 -->\n| old | row |\n<!-- end -->\n\nAfter | this | stays.\n"
    fresh = readme.sync(page)
    assert fresh == ("Before.\n\n<!-- table: some/file.md 2 -->\n\n| Forecaster | Answered |\n|---|---|\n| linear | 13 |\n\n"
                     "<!-- end -->\n\nAfter | this | stays.\n")
    assert readme.sync(fresh) == fresh


def test_stray_lines_are_the_quoted_lines_that_the_capture_does_not_have(monkeypatch):
    monkeypatch.setattr(readme, "read", lambda path: "$ a command\nits output\n")
    page = "<!-- lines: some/capture.txt -->\n```\n$ a command\n\nits output, edited\n```\n<!-- end -->\n"
    assert readme.stray_lines(page) == ["its output, edited"]


def test_the_readme_tables_are_the_tables_of_the_result_files():
    page = readme.read("README.md")
    marks = re.findall(r"<!-- table: (\S+) (\d)", page)
    assert ("predict/results/latest.md", "1") in marks and ("predict/results/latest-builtin.md", "4") in marks
    assert len(marks) == 5
    assert readme.sync(page) == page, "run: uv run python -m predict.readme"
    assert "| Forecaster | Due origins |" not in readme.TABLE.sub("", page)     # no table of the backtest outside the marks


def test_the_lines_quoted_from_the_prediction_capture_are_in_it():
    page = readme.read("README.md")
    assert page.count("<!-- lines: deploy/zabbix/demo-output-predict.txt -->") == 1
    assert readme.stray_lines(page) == []


def test_the_built_in_rows_are_the_same_in_the_two_result_files_apart_from_the_run_time():
    """latest.md is the run with the model, latest-builtin.md a later run without it. Only the ms column may differ."""
    def rows(path, number, cut):
        table = readme.table(readme.read(path), number).splitlines()[2:]
        return [r.rsplit("|", cut)[0] for r in table if "chronos" not in r]

    for number, cut in ((1, 2), (3, 1)):
        assert rows("predict/results/latest.md", number, cut) == rows("predict/results/latest-builtin.md", number, cut)
