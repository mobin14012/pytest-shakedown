"""Is a red pull request the author's fault?

Reads the failed jobs of a pull request, and looks for the same failures in runs of the same jobs on
the base branch and on other people's branches.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import quote

from .ci import WORKERS, Actions, _branch, _gh, _time
from .logs import outside, parse_log, same_error
from .runner import ShakedownError

BASE_RUNS = 4  # of the base branch, to compare with
OTHER_RUNS = 8  # failed runs of other branches
DAYS = 7  # how much older they may be than the pull request's run

BASE, OTHERS, OUTSIDE, UNKNOWN, ONLY_HERE = "base", "others", "outside", "unknown", "only here"


def check(target, fetch=_gh, log=lambda message: None):
    """Sort the failures of pull request `target`: OWNER/REPO#NUMBER, or its address."""
    match = re.fullmatch(r"(?:https?://github\.com/)?([\w.-]+/[\w.-]+?)(?:#|/pull/)(\d+)(?:[/?#].*)?", target)
    if not match:
        raise ShakedownError(f"expected OWNER/REPO#NUMBER or the address of a pull request, got {target!r}")
    with ThreadPoolExecutor(WORKERS) as pool:
        return _Check(match.group(1), int(match.group(2)), fetch, log, pool).result()


def _seen(failure, outcomes):
    """Addresses of the jobs where this test failed with the same error.

    Without a failure: of the jobs that failed without any test results.
    """
    if failure is None:
        return [o["url"] for o in outcomes if o["failed"] and not o["failures"]]
    return [o["url"] for o in outcomes if (f := o["failures"].get(failure["test"])) and same_error(
        failure["error_type"], failure["message"], f["error_type"], f["message"]) in ("same", None)]


class _Check(Actions):
    def __init__(self, repo, number, fetch, log, pool):
        super().__init__(repo, fetch, log, pool)
        self.number = number

    def result(self):
        pull = json.loads(self.fetch(f"repos/{self.repo}/pulls/{self.number}"))
        self.base = pull["base"]["ref"]
        runs = self.get(f"runs?head_sha={pull['head']['sha']}&per_page=100")["workflow_runs"]
        newest = {}
        for run in sorted(runs, key=lambda r: r["created_at"]):
            if run["conclusion"] not in ("cancelled", "skipped"):
                newest[run["workflow_id"]] = run
        runs = list(newest.values())
        failed = [r for r in runs if r["conclusion"] in ("failure", "timed_out")]
        self.log(f"{len(runs)} workflow runs, {len(failed)} failed")
        changed = self.changed_files()
        jobs = self.compare([c for found in self.pool.map(self.plan, failed) for c in found])
        for job in jobs:
            for test in job["tests"]:
                file = test["test"].partition("::")[0]
                test["changed_here"] = any(p == file or p.endswith("/" + file) for p in changed)
        return {"schema": 1, "repo": self.repo, "number": self.number, "commit": pull["head"]["sha"],
                "base": self.base, "runs": len(runs), "jobs": jobs,
                "waiting": sum(r["conclusion"] == "action_required" for r in runs),
                "unfinished": sum(r["status"] != "completed" for r in runs)}

    def changed_files(self):
        found, page = [], 1
        while len(some := json.loads(self.ask(f"pulls/{self.number}/files?per_page=100&page={page}") or "[]")):
            found += [f["filename"] for f in some]
            page += 1
            if len(some) < 100 or page > 30:
                break
        return found

    def plan(self, run):
        """The failed jobs of one run, each with the runs on the base branch and on others to compare it with."""
        bad = [j for j in self.jobs(f"{run['id']}/") or () if j["conclusion"] in ("failure", "timed_out")]
        when = _time(run["created_at"])
        first, last = (f"{t:%Y-%m-%dT%H:%M:%SZ}" for t in (when - timedelta(days=DAYS), when + timedelta(days=1)))
        flow = f"workflows/{run['workflow_id']}/runs?created={first}..{last}&per_page=30"
        # A run that was stopped says nothing. One of the base branch that passed says a lot.
        base = [r["id"] for r in self.get(f"{flow}&branch={quote(self.base, safe='')}&status=completed")["workflow_runs"]
                if r["conclusion"] in ("success", "failure", "timed_out") and r["head_sha"] != run["head_sha"]
                and (r.get("head_repository") or {}).get("full_name") == self.repo][:BASE_RUNS]
        others = {}
        for other in self.get(f"{flow}&status=failure")["workflow_runs"]:
            if _branch(other) not in (_branch(run), f"{self.repo}:{self.base}"):
                others.setdefault(_branch(other), other["id"])
        return [(job, base, list(others.values())[:OTHER_RUNS]) for job in bad]

    def compare(self, cases):
        """Every failure with the places where it was seen as well."""
        texts = self.pool.map(self.text, [job for job, _, _ in cases])
        failures = [[f for f in parse_log(text or "") if not f["retried"]] for text in texts]
        for (job, _, _), found in zip(cases, failures):
            self.log(f"  {job['name']}: {len(found)} failed test(s)")
        on_base = self.outcomes([(job["name"], base) for job, base, _ in cases])
        # Other branches are only needed for what the base branch does not explain.
        unexplained = [any(not _seen(f, base) for f in found) for found, base in zip(failures, on_base)]
        on_others = self.outcomes([(job["name"], others if needed else [])
                                   for (job, _, others), needed in zip(cases, unexplained)])
        result = []
        for (job, _, _), found, base, others in zip(cases, failures, on_base, on_others):
            result.append({"job": job["name"], "url": job["html_url"], "base_runs": len(base), "tests": [
                {"test": f["test"], "message": f["message"], "error_type": f["error_type"],
                 **self.verdict(_seen(f, base), _seen(f, others), outside(f["message"]))} for f in found]})
            if not found:
                # Then only the base branch says something. A lint job that fails on other branches as well
                # fails there for reasons of their own.
                where = _seen(None, base)
                result[-1] |= {"verdict": BASE if where else UNKNOWN, "on_base": where, "on_others": []}
        return result

    def outcomes(self, wanted):
        """For each (job name, runs): what that job did in those runs, where it finished."""
        pairs = list(dict.fromkeys((run, name) for name, runs in wanted for run in runs))
        self.log(f"comparing with {len(pairs)} other jobs")
        known = dict(zip(pairs, self.pool.map(lambda pair: self.outcome(*pair), pairs)))
        return [[known[run, name] for run in runs if known[run, name]] for name, runs in wanted]

    @staticmethod
    def verdict(on_base, on_others, is_outside):
        return {"verdict": BASE if on_base else OTHERS if on_others else OUTSIDE if is_outside else ONLY_HERE,
                "on_base": on_base, "on_others": on_others}

    def outcome(self, run, name):
        """What the job of this name did in another run; None when it was not there or did not finish."""
        job = next((j for j in self.once(self.jobs, f"{run}/") or () if j["name"] == name), None)
        if job is None or job["conclusion"] not in ("success", "failure", "timed_out"):
            return None
        failed = job["conclusion"] != "success"
        text = self.text(job) if failed else ""
        if text is None:
            return None
        return {"url": job["html_url"], "failed": failed,
                "failures": {f["test"]: f for f in parse_log(text) if not f["retried"]}}
