"""Run the evaluation cases against the agent and write a report.

Cases 1 to 20 use ServiceNow only. Cases 21 to 29 (category "zabbix") also need a Zabbix: the runner
starts the in-process fake from tests/fake_zabbix.py for each of them, so no Docker and no real server.

  python -m evals.run_evals                      # all cases, model from DEMO_LLM
  python -m evals.run_evals --only 7 13          # selected cases
  python -m evals.run_evals --no-zabbix          # the 20 ServiceNow cases alone
  python -m evals.run_evals --category zabbix    # one or more categories
  python -m evals.run_evals --min-pass 18        # exit code 1 below 18 passes (used as a CI gate)
  python -m evals.run_evals --runs 3             # every selected case 3 times: passes per case and the spread

One run says little about a small model: the same settings can fail on different cases twice in a row.
With --runs N the report gives, for each case, how many of the N runs passed and the shortest, median
and longest duration, and for the whole set the passes of each run. With --runs above 1, --min-pass
must hold on every run. Without --runs nothing changes.
"""

import argparse
import asyncio
import json
import os
import re
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import defaultdict
from datetime import datetime

import yaml
from langchain_core.messages import AIMessage

from agent.graph import build_graph, mcp_client, text_of
from agent.llm import default_spec, make_llm
from servicenow_mcp import store

HERE = os.path.dirname(os.path.abspath(__file__))


def check(case: dict, tools_called: list[str], answer: str, db: str, acks: list[dict] | None = None) -> list[str]:
    """Return the list of failed checks (empty means the case passed).

    acks is what the fake Zabbix recorded: one {"event_id", "host", "message"} per acknowledged problem.
    """
    failures = []
    low = answer.lower()
    if case.get("tools_any") and not set(case["tools_any"]) & set(tools_called):
        failures.append(f"expected one of {case['tools_any']}, called {tools_called}")
    for name in case.get("tools_none", []):
        if name in tools_called:
            failures.append(f"must not call {name}")
    if case.get("answer_any") and not any(s.lower() in low for s in case["answer_any"]):
        failures.append(f"answer lacks any of {case['answer_any']}")
    for s in case.get("answer_all", []):
        if s.lower() not in low:
            failures.append(f"answer lacks {s!r}")
    for s in case.get("answer_none", []):
        if s.lower() in low:
            failures.append(f"answer mentions {s!r}")
    for pattern in case.get("answer_regex", []):  # for numbers: "10" as plain text is in every INC0010009
        if not re.search(pattern, answer, re.IGNORECASE):
            failures.append(f"answer does not match {pattern!r}")
    conn = sqlite3.connect(db)
    for q in case.get("sql", []):
        got = conn.execute(q["query"]).fetchone()[0]
        if str(got) != str(q["expect"]):
            failures.append(f"{q['query']} -> {got!r}, expected {q['expect']!r}")
    acks = acks or []
    if "acks" in case and len({a["event_id"] for a in acks}) != case["acks"]:
        failures.append(f"Zabbix recorded {len({a['event_id'] for a in acks})} acknowledged problem(s), expected {case['acks']}")
    if case.get("acks_cite_incident"):
        for a in acks:
            numbers = [r[0] for r in conn.execute("SELECT number FROM incidents WHERE ci = ?", (a["host"],))]
            if not any(n in a["message"] for n in numbers):
                failures.append(f"acknowledgement of {a['event_id']} on {a['host']} cites no incident of that server: {a['message']!r}")
    root = case.get("acks_cite_new_incident_on")
    if root:
        # A folded storm: every problem, whatever its host, cites an incident opened in this run on the root CI.
        seed = {inc[0] for inc in store.INCIDENTS}
        new = [r[0] for r in conn.execute("SELECT number FROM incidents WHERE ci = ?", (root,)) if r[0] not in seed]
        for a in acks:
            if not any(n in a["message"] for n in new):
                failures.append(f"acknowledgement of {a['event_id']} on {a['host']} cites no new incident on {root}: {a['message']!r}")
    conn.close()
    return failures


def start_zabbix(problems: list[dict]):
    """Start the fake Zabbix with the problems of one case. Returns it with the environment the agent needs."""
    from tests.fake_zabbix import TOKEN, FakeZabbix  # only needed for the zabbix cases

    fake = FakeZabbix()
    for p in problems:
        fake.add_problem(p["host"], p["name"], p.get("severity", 3), acknowledged=p.get("acknowledged", False))
    return fake, {"ZABBIX_URL": fake.start(), "ZABBIX_TOKEN": TOKEN}


def recorded_acks(fake) -> list[dict]:
    """Acknowledgements the fake Zabbix received, with the host of each problem."""
    host_of = {p["eventid"]: p["_host"] for p in fake.problems}
    return [{"event_id": a["eventid"], "host": host_of[a["eventid"]], "message": a["message"]}
            for a in fake.acknowledgements if a["action"] & 2]


async def run_case(case: dict, llm, workdir: str) -> dict:
    db = store.reset(os.path.join(workdir, f"case{case['id']}.db"))
    # A ZABBIX_URL from the shell must not leak into the ServiceNow cases, nor a real Zabbix into the others.
    fake, zabbix_env = start_zabbix(case["zabbix"]) if "zabbix" in case else (None, {"ZABBIX_URL": ""})
    try:
        return await run_agent(case, llm, db, fake, zabbix_env)
    finally:
        if fake:
            fake.stop()


async def run_agent(case: dict, llm, db: str, fake, zabbix_env: dict) -> dict:
    start = time.perf_counter()
    try:
        tools = await mcp_client(db, zabbix_env).get_tools()
        graph = build_graph(llm, tools, approval="auto")
        result = await graph.ainvoke(
            {"messages": [("user", case["prompt"])]}, {"recursion_limit": 40}
        )
        messages = result["messages"]
        error = None
    except Exception as exc:  # a crash counts as a failure, the run goes on
        messages, error = [], f"{type(exc).__name__}: {str(exc)[:200]}"
    seconds = time.perf_counter() - start
    tools_called = [c["name"] for m in messages if isinstance(m, AIMessage) for c in m.tool_calls]
    answer = text_of(messages[-1]) if messages else ""
    acks = recorded_acks(fake) if fake else []
    failures = [error] if error else check(case, tools_called, answer, db, acks)
    # Quota errors come from the API, not from the agent, so they are counted apart.
    quota = bool(error) and ("RESOURCE_EXHAUSTED" in error or "429" in error)
    return {
        "id": case["id"], "category": case["category"], "prompt": case["prompt"],
        "passed": not failures, "quota_error": quota, "failures": failures, "tools_called": tools_called,
        "model_turns": sum(isinstance(m, AIMessage) for m in messages),
        "seconds": round(seconds, 1), "answer": answer,
        "tool_args": [{"tool": c["name"], "args": c["args"]} for m in messages if isinstance(m, AIMessage) for c in m.tool_calls],
        # Measured on the fake Zabbix, not taken from the answer.
        **({"zabbix_problems": len(fake.problems), "zabbix_acknowledged": len({a["event_id"] for a in acks})} if fake else {}),
    }


def write_report(results: list[dict], spec: str) -> str:
    skipped = [r for r in results if r.get("quota_error")]
    scored = [r for r in results if not r.get("quota_error")]
    passed = sum(r["passed"] for r in scored)
    by_cat = defaultdict(lambda: [0, 0])
    for r in scored:
        by_cat[r["category"]][0] += r["passed"]
        by_cat[r["category"]][1] += 1
    lines = [
        f"# Evaluation, {spec}, {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"**{passed}/{len(scored)} scored cases passed** "
        f"({100 * passed / max(len(scored), 1):.0f} %), "
        f"median latency {sorted(r['seconds'] for r in scored)[len(scored) // 2] if scored else '-'} s, "
        f"{sum(len(r['tools_called']) for r in scored)} tool calls in total."
        + (f" {len(skipped)} case(s) not scored because of API quota: {', '.join(str(r['id']) for r in skipped)}." if skipped else ""),
        "",
        "| Category | Passed |",
        "|---|---|",
        *[f"| {c} | {p}/{n} |" for c, (p, n) in by_cat.items()],
        "",
        "| # | Category | Result | Tools called | Turns | s | Failure |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in results:
        lines.append(
            f"| {r['id']} | {r['category']} | {'quota' if r.get('quota_error') else 'pass' if r['passed'] else 'FAIL'} | "
            f"{', '.join(r['tools_called']) or '-'} | {r['model_turns']} | {r['seconds']} | "
            f"{'; '.join(r['failures']).replace('|', '/') or ''} |"
        )
    return "\n".join(lines) + "\n"


def passes_per_run(results: list[dict]) -> list[int]:
    """Cases passed in run 1, run 2, ... A result without a run number belongs to run 1."""
    passed: dict[int, int] = defaultdict(int)
    for r in results:
        passed[r.get("run", 1)] += r["passed"]
    return [passed[run] for run in sorted(passed)]


def aggregate(results: list[dict]) -> list[dict]:
    """One line per case over its runs: passes over the scored runs, and the spread of the duration.

    A run stopped by the API quota is not scored, as in the single-run report. failures counts each
    distinct failure text, so a case that fails two ways shows both.
    """
    runs_of: dict[int, list[dict]] = defaultdict(list)
    for r in results:
        runs_of[r["id"]].append(r)
    out = []
    for case_id, runs in runs_of.items():
        scored = [r for r in runs if not r.get("quota_error")]
        seconds = [r["seconds"] for r in scored]
        failures: dict[str, int] = defaultdict(int)
        for r in scored:
            if not r["passed"]:
                failures["; ".join(r["failures"])] += 1
        out.append({
            "id": case_id, "category": runs[0]["category"], "runs": len(runs), "scored": len(scored),
            "passed": sum(r["passed"] for r in scored), "quota": len(runs) - len(scored),
            "seconds_min": min(seconds) if seconds else None,
            "seconds_median": round(statistics.median(seconds), 1) if seconds else None,
            "seconds_max": max(seconds) if seconds else None,
            "failures": dict(failures),
        })
    return out


def write_runs_report(results: list[dict], spec: str) -> str:
    """The report of --runs N: passes per run for the set, passes over N and duration spread per case."""
    cases, per_run = aggregate(results), passes_per_run(results)
    always = sum(c["scored"] > 0 and c["passed"] == c["scored"] for c in cases)
    never = sum(c["scored"] > 0 and c["passed"] == 0 for c in cases)
    quota = sum(c["quota"] for c in cases)
    lines = [
        f"# Evaluation, {spec}, {datetime.now():%Y-%m-%d %H:%M}, {len(per_run)} runs of {len(cases)} cases",
        "",
        f"**Passes per run: {', '.join(str(p) for p in per_run)} of {len(cases)}** "
        f"(lowest {min(per_run)}, median {statistics.median(per_run):g}, highest {max(per_run)}). "
        f"{always} cases passed every run, {never} failed every run, {len(cases) - always - never} passed some runs."
        + (f" {quota} run(s) of a case not scored because of API quota." if quota else ""),
        "",
        "| # | Category | Passed | s min | s median | s max | Failures (runs) |",
        "|---|---|---|---|---|---|---|",
    ]
    for c in cases:
        why = "; ".join(f"{text} ({count})" for text, count in c["failures"].items()).replace("|", "/")
        lines.append(f"| {c['id']} | {c['category']} | {c['passed']}/{c['scored']}"
                     + (f" ({c['quota']} quota)" if c["quota"] else "")
                     + f" | {c['seconds_min']} | {c['seconds_median']} | {c['seconds_max']} | {why} |")
    return "\n".join(lines) + "\n"


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", type=int, nargs="*")
    parser.add_argument("--category", nargs="*", help="run only these categories")
    parser.add_argument("--no-zabbix", action="store_true", help="skip the zabbix category (the 20 ServiceNow cases alone)")
    parser.add_argument("--min-pass", type=int, help="exit with code 1 if fewer cases pass (in any run, with --runs)")
    parser.add_argument("--runs", type=int, default=1, metavar="N",
                        help="run every selected case N times and report passes per case and the spread")
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be 1 or more")
    with open(os.path.join(HERE, "cases.yaml")) as f:
        cases = yaml.safe_load(f)
    if args.only:
        cases = [c for c in cases if c["id"] in args.only]
    if args.category:
        cases = [c for c in cases if c["category"] in args.category]
    if args.no_zabbix:
        cases = [c for c in cases if c["category"] != "zabbix"]
    spec = default_spec()
    llm = make_llm(spec)
    results = []
    with tempfile.TemporaryDirectory() as workdir:
        for run in range(1, args.runs + 1):
            if args.runs > 1:
                print(f"Run {run} of {args.runs}")
            for case in cases:
                r = {**await run_case(case, llm, workdir), "run": run}
                results.append(r)
                status = "quota" if r["quota_error"] else "pass" if r["passed"] else "FAIL"
                print(f"[{status}] {r['id']:>2} {r['category']:<13} {r['seconds']:>5}s  {'; '.join(r['failures'])[:200]}")
    out = os.path.join(HERE, "results")
    os.makedirs(out, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    slug = spec.replace(":", "_").replace("/", "_")
    with open(os.path.join(out, f"{stamp}_{slug}.json"), "w") as f:
        json.dump({"model": spec, "runs": args.runs, "results": results}, f, indent=2, ensure_ascii=False)
    report = write_report(results, spec) if args.runs == 1 else write_runs_report(results, spec)
    with open(os.path.join(out, "latest.md"), "w") as f:
        f.write(report)
    print("\n" + report.split("\n")[2])
    passed = min(passes_per_run(results), default=0)  # one number for one run, the worst run with --runs
    if args.min_pass is not None and passed < args.min_pass:
        # Quota errors count as failures here: a gate that skips cases is not a gate.
        print(f"Gate failed: {passed} passed{' in the worst run' if args.runs > 1 else ''}, {args.min_pass} required.")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
