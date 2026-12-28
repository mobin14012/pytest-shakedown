"""Finds flaky tests in GitHub Actions history.

Three things show that a test is flaky and not just broken:

- its job failed, and passed when it was run again on the same commit;
- pytest itself ran it again in the same job, and it passed (pytest-rerunfailures);
- it failed on unrelated branches with the same error, while the same job passed in runs in between.

The first two are proof. The third is strong evidence, for the many projects that never press "re-run".
"""
from __future__ import annotations

import json
import re
import statistics
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Lock
from urllib.parse import quote

from .logs import outside, parse_log, same_error
from .runner import ShakedownError

CROWD = 10  # more failures than this in one job usually means the machine was broken
FEW = 3  # a change that breaks something usually fails more jobs of a run than this
MIN_SECONDS = 90  # workflows that finish sooner label, lint or triage
WORKERS = 6  # downloads at the same time
GAPS = 6  # times between two failures of a test to look at
SHOWN = 25  # tests of each kind to print, and to check for a later fix
LOG_SECONDS, LIST_SECONDS = 180, 25  # time limits for one download
LOGS_KEPT = timedelta(days=90)  # GitHub deletes older ones, unless a project chose otherwise

RERUN, RETRY, BRANCHES = "passed on re-run", "passed on pytest's retry", "failed on unrelated branches"


class LimitReached(ShakedownError):
    """GitHub answers 5000 requests an hour. Going on without its answers would give a wrong result."""


def _gh(path):
    # A log is large. Anything else that takes long is stuck, and usually works the second time.
    limits = [LOG_SECONDS] if path.endswith("/logs") else [LIST_SECONDS, 2 * LIST_SECONDS]
    for limit in limits:
        try:
            done = subprocess.run(["gh", "api", path], capture_output=True, timeout=limit)
            break
        except FileNotFoundError as exc:
            raise ShakedownError("the GitHub CLI is needed for scanning: https://cli.github.com") from exc
        except subprocess.TimeoutExpired:
            pass
    else:
        raise ShakedownError(f"GitHub did not finish sending {path} in {limits[-1]} seconds")
    if done.returncode:
        said = done.stderr.decode("utf-8", "replace").strip()
        if "rate limit" in said.lower():
            raise LimitReached("GitHub's limit of requests per hour is reached. Try again in an hour")
        raise ShakedownError(f"GitHub: {said}")
    return done.stdout.decode("utf-8", "replace")


def scan(repo, pages=1, max_jobs=40, fetch=_gh, log=lambda message: None):
    """Return flaky tests of `repo`: proven ones first, then most frequent first."""
    with ThreadPoolExecutor(WORKERS) as pool:
        return _Scan(repo, pages, max_jobs, fetch, log, pool).result()


def _time(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _seconds(run):
    return (_time(run["updated_at"]) - _time(run["run_started_at"])).total_seconds()


def _branch(run):
    return f"{(run.get('head_repository') or {}).get('full_name')}:{run['head_branch']}"


def _most_alike(failures):
    """The failures with the error that was seen on the most branches. A test that fails for a different reason
    on every branch, such as one that checks the code's style, is not flaky."""
    alike = [[f for f in failures if same_error(one["error_type"], one["message"], f["error_type"], f["message"])
              in ("same", None)] for one in failures]
    return max(alike, key=lambda group: len({f["branch"] for f in group}))


class Actions:
    """Asks GitHub about the runs, jobs and logs of one repository."""

    def __init__(self, repo, fetch, log, pool):
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise ShakedownError(f"expected OWNER/REPO, got {repo!r}")
        self.repo, self.fetch, self.log, self.pool = repo, fetch, log, pool
        self.known, self.turn = {}, {}  # answers that are needed several times

    def get(self, path):
        return json.loads(self.fetch(f"repos/{self.repo}/actions/{path}"))

    def ask(self, path):
        """The answer, or None if GitHub does not have it (any more)."""
        try:
            return self.fetch(f"repos/{self.repo}/{path}")
        except LimitReached:
            raise
        except ShakedownError:
            return None

    def once(self, function, *arguments):
        """function(*arguments), asked only once even when several threads want it."""
        key = (function.__name__, *arguments)
        with self.turn.setdefault(key, Lock()):
            if key not in self.known:
                self.known[key] = function(*arguments)
            return self.known[key]

    def each(self, function, items):
        """Like map(), a few at a time, and only as many as the caller goes on to use."""
        size = 2 * WORKERS
        for i in range(0, len(items), size):
            yield from self.pool.map(function, items[i:i + size])

    def jobs(self, path):
        found, page = [], 1
        while text := self.ask(f"actions/runs/{path}jobs?per_page=100&page={page}"):
            answer = json.loads(text)
            found += answer["jobs"]
            if len(found) >= answer["total_count"] or not answer["jobs"]:
                return found
            page += 1
        return None

    def text(self, job):
        return self.ask(f"actions/jobs/{job['id']}/logs")


class _Scan(Actions):
    def __init__(self, repo, pages, max_jobs, fetch, log, pool):
        super().__init__(repo, fetch, log, pool)
        self.pages, self.max_jobs = pages, max_jobs
        self.jobs_read = self.unreadable = 0
        self.no_tests = Counter()  # kinds of job whose logs held no test results
        self.retrying = set()  # kinds of job where pytest runs failed tests again
        self.found = {}

    def result(self):
        good, bad = self.history()
        rerun = [r for r in good + bad if r["run_attempt"] > 1]
        self.log(f"{len(good)} passed and {len(bad)} failed test runs, {len(rerun)} of them run more than once")
        self.read(self.fixed_by_rerun(rerun), RERUN)
        self.read(self.lonely_failures(bad), BRANCHES)
        if self.retrying:
            self.read(self.retried(good), RETRY)
        tests = [t for t in self.pool.map(self.judge, self.found) if t]
        tests.sort(key=lambda t: (t["crowd"], t["evidence"] == BRANCHES, t["outside"], -t["count"]))
        shown = [t for likely in (False, True) for t in
                 [t for t in tests if not t["crowd"] and (t["evidence"] == BRANCHES) == likely][:SHOWN]]
        if shown:
            self.files = self.python_files()
        changes = dict(zip((t["test"] for t in shown), self.pool.map(self.changed_since, shown)))
        for test in tests:
            test["changed_since"] = changes.get(test["test"])
        return {"schema": 2, "repo": self.repo, "runs": len(good) + len(bad), "reruns": len(rerun),
                "jobs_read": self.jobs_read, "unreadable": self.unreadable, "tests": tests}

    # -- downloading ---------------------------------------------------------
    def runs(self, request):
        workflow, status, page = request
        return self.get(f"workflows/{workflow}/runs?status={status}&per_page=100&page={page}")["workflow_runs"]

    def history(self):
        """Newest runs of each workflow that takes long enough to be running tests."""
        flows = [w["id"] for w in self.get("workflows?per_page=100")["workflows"]
                 if w["state"] == "active" and not w["path"].startswith("dynamic/")]
        slow, good = [], []
        for flow, runs in zip(flows, self.each(self.runs, [(f, "success", 1) for f in flows])):
            if runs and statistics.median(map(_seconds, runs)) >= MIN_SECONDS:
                slow.append(flow)
                good += runs
        more = [(f, "success", p) for f in slow for p in range(2, self.pages + 1)]
        good += [r for runs in self.each(self.runs, more) for r in runs]
        failed = [(f, "failure", p) for f in slow for p in range(1, self.pages + 1)]
        bad = [r for runs in self.each(self.runs, failed) for r in runs]
        oldest = datetime.now(timezone.utc) - LOGS_KEPT
        return [sorted((r for r in runs if _time(r["created_at"]) > oldest),
                       key=lambda r: r["created_at"], reverse=True) for runs in (good, bad)]

    # -- choosing which logs to read -------------------------------------------
    def fixed_by_rerun(self, runs):
        """Jobs that failed in one attempt and passed in a later one."""
        def attempts(run):
            # When the run passed in the end, so did every job in its last attempt.
            last = run["run_attempt"] - (run["conclusion"] == "success")
            return [self.jobs(f"{run['id']}/attempts/{n}/") for n in range(1, last + 1)]

        for run, tries in zip(runs, self.each(attempts, runs)):
            self.unreadable += tries.count(None)
            tries = [t or [] for t in tries]
            for n, jobs in enumerate(tries):
                later = {j["name"] for t in tries[n + 1:] for j in t if j["conclusion"] == "success"}
                for job in jobs:
                    if job["conclusion"] == "failure" and (run["conclusion"] == "success" or job["name"] in later):
                        yield run, job

    def lonely_failures(self, runs):
        """Failed jobs of runs where nearly everything else passed: the newest such run of each branch."""
        newest = {}
        for run in runs:
            newest.setdefault((run["workflow_id"], _branch(run)), run)
        runs = list(newest.values())[:2 * self.max_jobs]
        for run, jobs in zip(runs, self.each(lambda run: self.jobs(f"{run['id']}/"), runs)):
            failed = [j for j in jobs or () if j["conclusion"] == "failure"]
            if len(failed) <= FEW:
                yield from ((run, job) for job in failed)

    def retried(self, runs):
        """Jobs that passed, of a kind that is known to run failed tests again."""
        runs = runs[:self.max_jobs]
        for run, jobs in zip(runs, self.each(lambda run: self.jobs(f"{run['id']}/"), runs)):
            yield from ((run, job) for job in jobs or ()
                        if job["conclusion"] == "success" and self.kind(run, job) in self.retrying)

    @staticmethod
    def kind(run, job):
        """The job without version numbers: 'test (3.12, linux)' and 'test (3.13, linux)' are one kind."""
        return run["workflow_id"], re.sub(r"[\d.]+", "", job["name"])

    # -- reading them ----------------------------------------------------------
    def read(self, jobs, evidence):
        left, jobs = self.max_jobs, iter(jobs)
        most = self.jobs_read + 2 * self.max_jobs
        while left > 0 and self.jobs_read < most:
            queue = []
            for run, job in jobs:
                if self.no_tests[self.kind(run, job)] < 2:
                    queue.append((run, job))
                if len(queue) == min(left, WORKERS):
                    break
            if not queue:
                return
            for (run, job), text in zip(queue, self.pool.map(self.text, [job for _, job in queue])):
                self.jobs_read += 1
                if text is None:
                    self.unreadable += 1
                    continue
                left -= self.keep(run, job, text, evidence)

    def keep(self, run, job, text, evidence):
        """Record this log's failures. Returns whether it was the log of a test run."""
        failures = parse_log(text)
        if evidence != RETRY:
            self.log(f"  {job['name']}: {sum(not f['retried'] for f in failures)} failed test(s)")
        useful = bool(failures) or "test session starts" in text
        if not useful:
            self.no_tests[self.kind(run, job)] += 1
        if re.search(r"plugins: .*\brerunfailures-", text):
            self.retrying.add(self.kind(run, job))
        for failure in failures:
            failure.update(commit=run["head_sha"], branch=_branch(run), workflow=run["workflow_id"],
                           ran_at=run["created_at"], url=job["html_url"], job=job["name"],
                           evidence=RETRY if failure.pop("retried") else evidence)
            if evidence != RETRY or failure["evidence"] == RETRY:
                self.found.setdefault(failure["test"], []).append(failure)
        return useful

    # -- judging ---------------------------------------------------------------
    def judge(self, test):
        failures = sorted(self.found[test], key=lambda f: f["failed_together"])
        proven = [f for f in failures if f["evidence"] != BRANCHES]
        if not proven:
            failures = _most_alike(failures)
            if not self.comes_and_goes(failures):
                return None
        failures = proven + [f for f in failures if f not in proven]
        return {"test": test, "count": len({(f["commit"], f["job"]) for f in failures}),
                "branches": len({f["branch"] for f in failures}), "evidence": failures[0]["evidence"],
                "last_failed": max(f["ran_at"] for f in failures)[:10],
                "crowd": failures[0]["failed_together"] > CROWD,
                "outside": all(outside(f["message"]) for f in failures), "failures": failures}

    def comes_and_goes(self, failures):
        """Did it fail on several branches, while the same job passed in between most of the failures?

        A test that was simply broken for a while fails in every run until somebody repairs it.
        """
        if len({f["branch"] for f in failures}) < 2:
            return False
        times = sorted({f["ran_at"] for f in failures})
        gaps = list(zip(times, times[1:]))
        if len(gaps) > GAPS:
            gaps = [gaps[i * len(gaps) // GAPS] for i in range(GAPS)]
        jobs = {}
        for failure in failures:
            jobs.setdefault(failure["workflow"], set()).add(failure["job"])
        commits = {f["commit"] for f in failures}
        passed = sum(self.passed_between(jobs, commits, *gap) for gap in gaps)
        return 2 * passed > len(gaps)

    def passed_between(self, jobs, failed, first, last):
        """Did one of these jobs pass, on a commit that is not one of the failed ones?"""
        return any(names & passed and commit not in failed
                   for flow, names in jobs.items() for status in ("success", "failure")
                   for commit, passed in self.once(self.passed_jobs, flow, status, first, last))

    def passed_jobs(self, flow, status, first, last):
        """Names of the jobs that passed in some runs of that time. A run can fail because of one other job,
        or pass although an optional job in it always fails."""
        path = f"workflows/{flow}/runs?status={status}&per_page=3&created={first}..{last}"
        return [(run["head_sha"], {job["name"] for job in self.jobs(f"{run['id']}/") or ()
                                   if job["conclusion"] == "success"})
                for run in self.get(path)["workflow_runs"]]

    # -- is it fixed already? --------------------------------------------------
    def python_files(self):
        tree = self.ask("git/trees/HEAD?recursive=1")
        return {f["path"] for f in json.loads(tree)["tree"] if f["path"].endswith(".py")} if tree else set()

    def changed_since(self, test):
        """The newest commit after its last failure that touched the test's file or a conftest.py above it."""
        file = re.sub(r"^(\.\./)+", "", test["test"].partition("::")[0])
        if file not in self.files:  # pytest may have been started in a folder further down
            longer = [path for path in self.files if path.endswith("/" + file)]
            file = longer[0] if len(longer) == 1 else file
        folders = file.split("/")[:-1]
        shared = ["/".join([*folders[:n], "conftest.py"]) for n in range(len(folders), -1, -1)]
        last = max(f["ran_at"] for f in test["failures"])
        for path in [file, *(s for s in shared if s in self.files)]:
            commit = self.once(self.newest_commit, path)
            if commit and commit["commit"]["committer"]["date"] > last:
                return {"commit": commit["sha"][:9], "title": commit["commit"]["message"].splitlines()[0], "file": path}
        return None

    def newest_commit(self, path):
        commits = json.loads(self.ask(f"commits?path={quote(path)}&per_page=1") or "[]")
        return commits[0] if commits else None
