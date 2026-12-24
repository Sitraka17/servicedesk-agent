"""Copy the scores of evaluation runs into README.md, from the JSON files the runner wrote.

  python -m evals.readme            # rewrite the marked blocks of README.md from the result files
  python -m evals.readme --check    # change nothing, exit 1 if README.md and the files disagree

README.md marks what is copied with HTML comments, which GitHub does not show:

  <!-- evals: evals/results/FILE.json categories -->   one run: passes and durations per category
  <!-- evals: evals/results/FILE.json failed -->       one run: the cases that failed, with the reason
  <!-- evals: evals/results/FILE.json cases -->        --runs N: passes over N and durations per case
  <!-- end -->                                         closes each of them

So a score in a marked block of the README is a score of a file written by a run, and
tests/test_evals_readme.py fails when the two drift apart. The text around the blocks is written
by hand and is not checked.
"""

import argparse
import json
import os
import re
import statistics

from evals.run_evals import aggregate, passes_per_run

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK = re.compile(r"(<!-- evals: (\S+) (\w+) -->\n).*?(<!-- end -->)", re.S)


def load(path: str) -> list[dict]:
    with open(os.path.join(ROOT, path)) as f:
        return json.load(f)["results"]


def cell(text: str, limit: int = 160) -> str:
    """One line that fits in a table cell."""
    text = " ".join(str(text).split()).replace("|", "/")
    return text if len(text) <= limit else text[:limit - 3] + "..."


def categories(results: list[dict]) -> str:
    """Passes per category of one run, with the median and the longest duration, and a total row."""
    scored = [r for r in results if not r.get("quota_error")]
    groups: dict[str, list[dict]] = {}
    for r in scored:
        groups.setdefault(r["category"], []).append(r)
    rows = ["| Category | Passed | Median s | Longest s |", "|---|---|---|---|"]
    for name, group in [*groups.items(), ("**Total**", scored)]:
        seconds = [r["seconds"] for r in group]
        rows.append(f"| {name} | {sum(r['passed'] for r in group)}/{len(group)} | "
                    f"{statistics.median(seconds):.1f} | {max(seconds):.1f} |")
    return "\n".join(rows) + "\n"


def failed(results: list[dict]) -> str:
    """The cases of one run that did not pass: what was called and what the grader said."""
    rows = ["| # | Category | Tools called | s | What the grader said |", "|---|---|---|---|---|"]
    rows += [f"| {r['id']} | {r['category']} | {', '.join(r['tools_called']) or '-'} | {r['seconds']} | "
             f"{cell('; '.join(r['failures']))} |" for r in results if not r["passed"]]
    return "\n".join(rows) + "\n" if len(rows) > 2 else "No case failed.\n"


def cases(results: list[dict]) -> str:
    """Passes over the runs and the spread of the duration for each case, then the passes of each run."""
    prompt = {r["id"]: r.get("prompt", "") for r in results}
    rows = ["| # | Request | Passed | s min | s median | s max |", "|---|---|---|---|---|---|"]
    rows += [f"| {c['id']} | {cell(prompt[c['id']], 70)} | {c['passed']}/{c['scored']} | "
             f"{c['seconds_min']} | {c['seconds_median']} | {c['seconds_max']} |" for c in aggregate(results)]
    per_run = passes_per_run(results)
    total = sum(r["seconds"] for r in results)
    return ("\n".join(rows) + f"\n\nPasses per run: {', '.join(str(p) for p in per_run)} of {len(prompt)}. "
            f"The {len(results)} case runs took {total / 60:.0f} minutes in all.\n")


KINDS = {"categories": categories, "failed": failed, "cases": cases}


def sync(text: str) -> str:
    """The README with every marked block replaced by what its file says."""
    return BLOCK.sub(lambda m: m.group(1) + "\n" + KINDS[m.group(3)](load(m.group(2))) + "\n" + m.group(4), text)


def main():
    parser = argparse.ArgumentParser(description="Copy evaluation scores into README.md, or check them.")
    parser.add_argument("--check", action="store_true", help="write nothing, exit 1 on a difference")
    args = parser.parse_args()
    path = os.path.join(ROOT, "README.md")
    with open(path) as f:
        text = f.read()
    fresh = sync(text)
    if args.check:
        if fresh != text:
            print("README.md does not match the result files. Run: uv run python -m evals.readme")
        raise SystemExit(1 if fresh != text else 0)
    if fresh != text:
        with open(path, "w") as f:
            f.write(fresh)
    print("README.md updated." if fresh != text else "README.md already matches the result files.")


if __name__ == "__main__":
    main()
