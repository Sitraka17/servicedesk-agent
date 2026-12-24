"""Copy the tables of the backtest into README.md, and check the lines quoted from a capture.

  python -m predict.readme            # rewrite the marked tables of README.md from the result files
  python -m predict.readme --check    # change nothing, exit 1 if README.md and the files disagree

README.md marks what is copied with HTML comments, which GitHub does not show:

  <!-- table: predict/results/latest.md 2 -->            table 2 of that file, every row
  <!-- table: predict/results/latest.md 2 chronos -->    its header and the rows that name chronos
  <!-- lines: deploy/zabbix/demo-output-predict.txt -->  checked only: every line of the block is in the file
  <!-- end -->                                           closes each of them

So a number in a marked table of the README is a number of a file written by a run, and
tests/test_predict_readme.py fails when the two drift apart. The text around the tables is written
by hand and is not checked.
"""

import argparse
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TABLE = re.compile(r"(<!-- table: (\S+) (\d+)(?: (\S+))? -->\n).*?(<!-- end -->)", re.S)
LINES = re.compile(r"<!-- lines: (\S+) -->\n(.*?)<!-- end -->", re.S)


def read(path: str) -> str:
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


def table(report: str, number: int, only: str | None = None) -> str:
    """The rows of the table under the heading "## number." of a report, as they are in the file.

    only keeps the two header rows and the rows where that word stands alone.
    """
    section = re.search(rf"^## {number}\. .*?(?=^## |\Z)", report, re.S | re.M)
    if section is None:
        raise ValueError(f"No table {number} in the report.")
    rows = [line for line in section.group(0).splitlines() if line.startswith("|")]
    if only:
        rows = rows[:2] + [r for r in rows[2:] if re.search(rf"\b{re.escape(only)}\b", r)]
    if len(rows) < 3:
        raise ValueError(f"Table {number} has no row" + (f" for {only}." if only else "."))
    return "\n".join(rows) + "\n"


def sync(text: str) -> str:
    """The README with every marked table replaced by what its file says."""
    return TABLE.sub(lambda m: m.group(1) + "\n" + table(read(m.group(2)), int(m.group(3)), m.group(4)) + "\n" + m.group(5),
                     text)


def stray_lines(text: str) -> list[str]:
    """Lines of a marked code block that are not in the capture they are said to come from."""
    stray = []
    for path, block in LINES.findall(text):
        captured = set(read(path).splitlines())
        stray += [line for line in block.splitlines()
                  if line.strip() and not line.startswith("```") and line not in captured]
    return stray


def main():
    parser = argparse.ArgumentParser(description="Copy the backtest tables into README.md, or check them.")
    parser.add_argument("--check", action="store_true", help="write nothing, exit 1 on a difference")
    args = parser.parse_args()
    text = read("README.md")
    fresh, stray = sync(text), stray_lines(text)
    for line in stray:
        print(f"Not in its capture: {line}")
    if args.check:
        if fresh != text:
            print("README.md does not match the result files. Run: uv run python -m predict.readme")
        raise SystemExit(1 if fresh != text or stray else 0)
    if fresh != text:
        with open(os.path.join(ROOT, "README.md"), "w") as f:
            f.write(fresh)
    print("README.md updated." if fresh != text else "README.md already matches the result files.")
    raise SystemExit(1 if stray else 0)


if __name__ == "__main__":
    main()
