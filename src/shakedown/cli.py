"""Command line: scan, check, diagnose, run, login, demo."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
import webbrowser
from pathlib import Path

from . import __version__, check, ci, explain, report
from .engine import AXES, Doctor
from .runner import Condition, Runner, ShakedownError


def _log(message):
    print(message, file=sys.stderr, flush=True)


def _positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _axes(value):
    names = value.split(",")
    unknown = [n for n in names if n not in AXES]
    if unknown:
        raise argparse.ArgumentTypeError(f"unknown: {', '.join(unknown)}; choose from {', '.join(AXES)}")
    return names


def build_parser():
    parser = argparse.ArgumentParser(
        prog="shakedown", description="Makes flaky pytest tests fail on demand, and shows why.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("scan", help="find proven flakes in a repo's GitHub Actions history")
    p.add_argument("repo", metavar="OWNER/REPO")
    p.add_argument("--pages", type=_positive, default=1, help="pages of 100 runs to search in each test workflow (default 1)")
    p.add_argument("--max-jobs", type=_positive, default=40, help="most logs of test jobs to read for each kind of evidence (default 40)")
    p.add_argument("-o", "--output", default="shakedown-cases.json")

    p = sub.add_parser("check", help="find out whether the failures of a pull request are its own fault")
    p.add_argument("pull", metavar="OWNER/REPO#NUMBER", help="a GitHub pull request; its address works too")
    p.add_argument("--json", help="also write the result as JSON")

    def project_options(p):
        p.add_argument("--project", default=".", help="folder to run pytest in (default: here)")
        p.add_argument("--python", help="the project's Python interpreter (default: this one)")
        p.add_argument("--timeout", type=float, default=120, help="seconds before a run counts as hung")

    def diagnose_options(p):
        p.add_argument("--confirm", type=_positive, default=10, help="runs per side to confirm (default 10)")
        p.add_argument("--seeds", type=_positive, default=20, help="random and hash seeds to try (default 20)")
        p.add_argument("--sweep", type=_positive, default=500,
                       help="more random seeds to try quickly in one process, for up to a "
                            "quarter of --budget (default 500)")
        p.add_argument("--budget", type=float, default=600, help="time limit in seconds (default 600)")
        p.add_argument("--axes", type=_axes, help="only try these, comma separated: " + ",".join(AXES))
        p.add_argument("--all", action="store_true", help="keep going after a clear cause is found")
        p.add_argument("--explain", metavar="AI", help="add a plain-English summary: ollama:MODEL (stays on this "
                       "computer) or chatgpt[:MODEL] (sends the test's name and error to OpenAI)")
        p.add_argument("--html", default="shakedown-report.html", help="report file")
        p.add_argument("--json", help="also write the diagnosis as JSON")
        p.add_argument("--issue", metavar="FILE", help="also write the result as Markdown, to start a bug report")
        p.add_argument("--open", action="store_true", help="open the report in a browser")

    p = sub.add_parser("diagnose", help="find out what makes a test fail")
    p.add_argument("test", nargs="?", help="pytest id; default: the top test in --cases")
    p.add_argument("--cases", help="file from `shakedown scan`: replay that CI failure's conditions")
    p.add_argument("--suite", nargs="*", default=[], help="paths to look for interfering tests in")
    project_options(p)
    diagnose_options(p)

    p = sub.add_parser("run", help="run a test under exact conditions (used to reproduce a report)")
    p.add_argument("test")
    p.add_argument("--times", type=_positive, default=10)
    project_options(p)
    p.add_argument("--hash-seed", type=int)
    p.add_argument("--rng-seed", type=int)
    p.add_argument("--clock", help="ISO date and time")
    p.add_argument("--tz")
    p.add_argument("--network", help="'block', or seconds of latency")
    p.add_argument("--thread-delay", type=float)
    p.add_argument("--io-delay", type=float, help="seconds by which sockets and pipes answer late")
    p.add_argument("--pause-at", action="append", default=[], metavar="FILE:FUNCTION",
                   help="pause whenever this function of the project is entered (first 3 times)")
    p.add_argument("--pause", type=float, default=0.2, help="how long, in seconds (default 0.2)")
    p.add_argument("--copies", type=_positive, default=1)
    p.add_argument("--in-turn", action="store_true", help="run the copies one after another")
    p.add_argument("--load", type=int, default=0)
    p.add_argument("--after", action="append", default=[], metavar="TEST")

    p = sub.add_parser("login", help="sign in with ChatGPT, for --explain chatgpt")
    p.add_argument("--status", action="store_true", help="only show whether you are signed in")
    p.add_argument("--device", action="store_true", help="show a code to type in on another device")

    p = sub.add_parser("demo", help="diagnose built-in flaky tests, to see how it works")
    p.add_argument("test", nargs="?", default="order",
                   choices=["order", "hash", "rng", "clock", "threads", "copies"])
    diagnose_options(p)
    return parser


def _scan(args):
    result = ci.scan(args.repo, args.pages, args.max_jobs, log=_log)
    Path(args.output).write_text(json.dumps(result, indent=1), encoding="utf-8")
    if result["unreadable"]:
        print(f"{result['unreadable']} logs could not be read (GitHub deletes them after a while).")
    if not result["tests"]:
        print(f"No flaky pytest tests found in {result['jobs_read']} job logs.")
        return 1
    crowd = sum(t["crowd"] for t in result["tests"])
    proven = [t for t in result["tests"] if not t["crowd"] and t["evidence"] != ci.BRANCHES]
    likely = [t for t in result["tests"] if not t["crowd"] and t["evidence"] == ci.BRANCHES]
    for title, tests in (("proven flaky: failed, then passed on the same commit", proven),
                         ("probably flaky: failed on unrelated branches, with passing runs in between", likely)):
        if tests:
            print(f"\n{len(tests)} {title}\n")
        for t in tests[:ci.SHOWN]:
            print(f"{t['count']:>4}x  {t['test']}\n       last on {t['last_failed']}  "
                  f"{(t['failures'][0]['message'] or '')[:100]}")
            if t["outside"]:
                print("       a server on the internet was down or busy, so the project's code may be fine")
            if change := t["changed_since"]:
                print(f"       maybe fixed: {change['file'].rsplit('/', 1)[-1]} changed in "
                      f"{change['commit']} {change['title'][:80]}")
    if crowd:
        print(f"\n{crowd} more only failed together with over {ci.CROWD} others. That is usually a broken machine.")
    print(f"\nSaved to {args.output}. In a checkout of the project, run:"
          f"\n  shakedown diagnose --cases {args.output}")
    return 0


def _check(args):
    result = check.check(args.pull, log=_log)
    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=1), encoding="utf-8")
    print(report.pull_request(result))
    return int(any(item["verdict"] in (check.ONLY_HERE, check.UNKNOWN) for job in result["jobs"] for item in job["tests"] or [job]))


def _pick_case(path, test):
    try:
        cases = json.loads(Path(path).read_text(encoding="utf-8"))["tests"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ShakedownError(f"cannot read cases from {path}: {exc}") from exc
    if test is None:  # rather one that nobody has worked on since it failed
        cases.sort(key=lambda case: bool(case.get("changed_since")))
    for case in cases:
        if test in (None, case["test"]):
            return case["test"], case["failures"][0]
    # CI may have tested an installed copy, under a different folder.
    for case in cases if test else ():
        if case["test"].rsplit("/", 1)[-1] == test.rsplit("/", 1)[-1]:
            return test, case["failures"][0]
    raise ShakedownError(f"{test} is not in {path}" if test else f"{path} lists no tests")


def _diagnose(args, test, case, runner, suite=()):
    _log(f"diagnosing {test}")
    doctor = Doctor(runner, test, ci=case, confirm=args.confirm, seeds=args.seeds,
                    sweep=args.sweep,
                    budget=args.budget, exhaustive=args.all, axes=args.axes, suite=suite, log=_log)
    result = doctor.diagnose()
    problem = None
    if args.explain:
        try:
            result.explanation = explain.explain(result, args.explain)
        except ShakedownError as exc:
            problem = exc  # the diagnosis is still worth showing
    print(report.text(result))
    page = Path(args.html).resolve()
    page.write_text(report.html(result), encoding="utf-8")
    print(f"report: {page}")
    if args.json:
        Path(args.json).write_text(json.dumps(result.to_dict(), indent=1), encoding="utf-8")
    if args.issue and result.causes:
        Path(args.issue).write_text(report.markdown(result), encoding="utf-8")
        print(f"text for a bug report: {args.issue}")
    if args.open:
        webbrowser.open(page.as_uri())
    if problem:
        _log(f"warning: {problem}")
    return 0 if result.causes else 1


def _run(args):
    if args.network not in (None, "block"):
        try:
            float(args.network)
        except ValueError:
            raise ShakedownError("--network takes 'block' or a number of seconds") from None
    condition = Condition(
        hash_seed=args.hash_seed, rng_seed=args.rng_seed, clock=args.clock, tz=args.tz,
        network=args.network, thread_delay=args.thread_delay, io_delay=args.io_delay,
        pause_at=tuple(args.pause_at), pause=args.pause, copies=args.copies,
        in_turn=args.in_turn, load=args.load,
        after=tuple(args.after))
    runner = Runner(args.project, args.python, args.timeout)
    if args.clock and not runner.has["time_machine"]:
        raise ShakedownError("--clock needs time-machine in the project's environment")
    print(f"{args.test}\n{condition.describe()}")
    fails, last = 0, None
    for _ in range(args.times):
        outcome = runner.run(args.test, condition)
        print("F" if outcome.failed else ".", end="", flush=True)
        if outcome.failed:
            fails, last = fails + 1, outcome
    print(f"\nfailed {fails}/{args.times}")
    if last:
        print(f"{last.type}: {last.message}")
    return 1 if fails else 0


def _login(args):
    if args.status:
        status = explain.chatgpt_status()
        print(status or "Not signed in. Run `shakedown login`.")
        return 0 if status else 1
    return explain.chatgpt_login(args.device)


def _demo(args):
    names = {"order": "test_prices.py::test_default_currency",
             "hash": "test_demo.py::test_tag_line", "rng": "test_demo.py::test_discount_code",
             "clock": "test_demo.py::test_next_month", "threads": "test_demo.py::test_worker_result",
             "copies": "test_demo.py::test_server_port"}
    with tempfile.TemporaryDirectory(prefix="shakedown-demo-") as tmp:
        project = Path(tmp) / "demo"
        shutil.copytree(Path(__file__).parent / "demo_project", project,
                        ignore=shutil.ignore_patterns("__pycache__"))
        return _diagnose(args, names[args.test], None, Runner(project))


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "scan":
            return _scan(args)
        if args.cmd == "check":
            return _check(args)
        if args.cmd == "run":
            return _run(args)
        if args.cmd == "login":
            return _login(args)
        if args.cmd == "demo":
            return _demo(args)
        test, case = args.test, None
        if args.cases:
            test, case = _pick_case(args.cases, args.test)
        elif not test:
            raise ShakedownError("name a test, or pass --cases")
        return _diagnose(args, test, case, Runner(args.project, args.python, args.timeout), args.suite)
    except ShakedownError as exc:
        _log(f"error: {exc}")
        return 2
    except KeyboardInterrupt:
        return 130
