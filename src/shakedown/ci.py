"""Finds proven flakes in GitHub Actions history.

The signal: a job that failed and then passed when re-run on the same commit.
The code did not change, so whatever failed in between is flaky.
"""
from __future__ import annotations

import json
import re
import subprocess

from .runner import ShakedownError

_STAMP = re.compile(r"^\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_SUMMARY = re.compile(r"^(?:FAILED|ERROR) (\S+\.py::.+?)(?: - (.*))?$")
_VERBOSE = re.compile(r"^(\S+\.py::.+?) (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b.*\[ *\d+%\]$")
_XDIST = re.compile(r"^\[(gw\d+)\] \[ *\d+%\] (PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS) (\S+\.py::.+?)\s*$")
_SEED = re.compile(r"Using --randomly-seed=(\d+)")
_PLATFORM = re.compile(r"^platform (\S+) -- Python (\S+?),")
_SESSION = re.compile(r"^=+ test session starts")
_ERROR_TYPE = re.compile(r"^((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)(?:[:(]|$)")


def error_type(message):
    """'ValueError: x' -> 'ValueError'; 'assert 1 == 2' -> 'AssertionError'."""
    if not message:
        return None
    if message.startswith("assert "):
        return "AssertionError"
    match = _ERROR_TYPE.match(message)
    return match.group(1).rsplit(".", 1)[-1] if match else None


def parse_log(text):
    """Extract every failed test from one job log, with the conditions it ran under."""
    failures, order, seen_at = {}, [], {}
    platform = python = seed = None
    for raw in text.splitlines():
        stamp = _STAMP.match(raw)
        when = stamp.group(1) + "+00:00" if stamp else None
        line = _ANSI.sub("", raw[stamp.end():] if stamp else raw).rstrip()
        if _SESSION.match(line):
            order, seen_at, platform, python, seed = [], {}, None, None, None
        elif match := _PLATFORM.match(line):
            platform, python = match.groups()
        elif match := _SEED.search(line):
            seed = int(match.group(1))
        elif match := _XDIST.match(line):
            order.append((match.group(1), match.group(3)))
            seen_at[match.group(3)] = when
        elif match := _VERBOSE.match(line):
            order.append((None, match.group(1)))
            seen_at[match.group(1)] = when
        elif match := _SUMMARY.match(line):
            nodeid, message = match.groups()
            worker = next((w for w, n in order if n == nodeid), None)
            mine = [n for w, n in order if w == worker]
            failures[nodeid] = {
                "test": nodeid, "message": message, "error_type": error_type(message),
                "failed_at": seen_at.get(nodeid) or when, "platform": platform, "python": python,
                "randomly_seed": seed,
                "ran_before": mine[:mine.index(nodeid)] if nodeid in mine else [],
            }
    return list(failures.values())


def _gh(path):
    try:
        done = subprocess.run(["gh", "api", path], capture_output=True)
    except FileNotFoundError as exc:
        raise ShakedownError("the GitHub CLI is needed for scanning: https://cli.github.com") from exc
    if done.returncode:
        raise ShakedownError(f"GitHub: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout.decode("utf-8", "replace")


def scan(repo, pages=3, max_jobs=40, fetch=_gh, log=lambda message: None):
    """Return flaky tests of `repo`, most frequent first."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ShakedownError(f"expected OWNER/REPO, got {repo!r}")
    rerun = []
    for page in range(1, pages + 1):
        runs = json.loads(fetch(
            f"repos/{repo}/actions/runs?status=success&per_page=100&page={page}"))["workflow_runs"]
        rerun += [r for r in runs if r["run_attempt"] > 1]
        if len(runs) < 100:
            break
    log(f"{len(rerun)} runs passed only after a re-run")

    found, jobs_read, unreadable = {}, 0, 0
    for run in rerun:
        for attempt in range(1, run["run_attempt"]):
            if jobs_read >= max_jobs:
                break
            try:
                jobs = json.loads(fetch(
                    f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100"))
            except ShakedownError:
                unreadable += 1
                continue
            for job in jobs["jobs"]:
                if job["conclusion"] != "failure" or jobs_read >= max_jobs:
                    continue
                jobs_read += 1
                try:
                    text = fetch(f"repos/{repo}/actions/jobs/{job['id']}/logs")
                except ShakedownError:  # logs expire after 90 days by default
                    unreadable += 1
                    continue
                failures = parse_log(text)
                log(f"  {job['name']}: {len(failures)} failed test(s)")
                for failure in failures:
                    failure.update(commit=run["head_sha"], url=job["html_url"], job=job["name"])
                    found.setdefault(failure["test"], []).append(failure)
    tests = [{"test": t, "count": len({(f["commit"], f["job"]) for f in fs}), "failures": fs}
             for t, fs in found.items()]
    tests.sort(key=lambda t: -t["count"])
    return {"schema": 1, "repo": repo, "reruns": len(rerun), "jobs_read": jobs_read,
            "unreadable": unreadable, "tests": tests}
