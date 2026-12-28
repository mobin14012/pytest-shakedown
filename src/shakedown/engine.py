"""The diagnosis: screen many conditions cheaply, then confirm on fresh runs.

A cause is only claimed when two settings of the *same* knob give significantly
different failure rates, in runs that were not used to pick those settings.
"""
from __future__ import annotations

import os
import random
import time
from dataclasses import asdict, dataclass, field, replace

from .logs import error_type, same_error
from .runner import Condition, Runner, NotReached
from .stats import fisher_greater

ALPHA = 0.05

AXES = {
    "order": "Test-order dependence",
    "hash": "Hash-order dependence",
    "rng": "Unseeded randomness",
    "clock": "Date or time of day",
    "tz": "Timezone",
    "network": "Live network dependence",
    "threads": "Thread timing (race)",
    "io": "Async timing (a reply comes late)",
    "copies": "Shared resource (parallel runs collide)",
    "pauses": "Timing (race or tight time limit)",
    "load": "Slow machine (CPU load)",
}

ADVICE = {
    "order": "State leaks between tests (globals, os.environ, files, caches). Reset it in a fixture.",
    "hash": "Something relies on set order or hash(). Sort before comparing.",
    "rng": "Seed the generator in the test, or assert properties that hold for every value.",
    "clock": "The code reads the real clock. Pass the time in, or freeze it in the test.",
    "tz": "Local and UTC times are mixed. Use timezone-aware datetimes throughout.",
    "network": "The test reaches a real server. Replace it with a stub or a local server.",
    "threads": "The test assumes a thread finishes in time. Wait on join() or an Event, not sleep().",
    "io": "The test gives a connection, reply or child process a fixed time to arrive. Wait for the event itself.",
    "copies": "Copies share a file, port or directory. Use tmp_path, or bind to port 0.",
    "pauses": "A short pause at the start of this function is enough to break the test. Look at what another "
              "thread, process or timer can do just before it runs.",
    "load": "The test has a time limit that a busy machine misses. Wait for the event, not the clock.",
}

ORDINARY_CLOCK = "2025-06-11T12:00:00+00:00"  # a dull Wednesday noon
CLOCKS = [
    "2024-02-29T12:00:00+00:00",  # leap day
    "2025-12-31T23:59:59+00:00",  # year rolls over during the test
    "2025-01-31T12:00:00+00:00",  # "same day next month" does not exist
    "2025-06-14T12:00:00+00:00",  # weekend
    "2025-06-11T00:00:30+00:00",  # just after midnight
]
PAUSE_GROUP = 8  # functions slowed down together while searching
SHUFFLES = 8  # random orders of the whole suite to try
ZONES = ["UTC0", "AAA+11", "BBB-13"]  # POSIX sign: +11 is west of Greenwich


@dataclass
class Trial:
    """All runs made under one condition, in one phase."""

    axis: str
    phase: str  # baseline, screen, confirm-fail, confirm-pass
    condition: Condition
    outcomes: list = field(default_factory=list)

    @property
    def n(self):
        return len(self.outcomes)

    @property
    def fails(self):
        return sum(o.failed for o in self.outcomes)

    @property
    def rate(self):
        return self.fails / self.n if self.n else 0.0


@dataclass
class Cause:
    axis: str
    failing: Trial
    passing: Trial
    p_value: float
    matches_ci: bool | None  # the error's type. None: no CI failure to compare with
    same_message: bool | None = None  # and what it says

    @property
    def title(self):
        return AXES[self.axis]


@dataclass
class Diagnosis:
    nodeid: str
    project: str
    trials: list
    causes: list
    skipped: list
    runs: int
    seconds: float
    out_of_budget: bool
    ci: dict | None = None
    explanation: str | None = None

    @property
    def baseline(self):
        return self.trials[0]

    @property
    def verdict(self):
        if self.causes:
            return "cause-found"
        base = self.baseline
        if base.fails == base.n:
            return "always-fails"
        return "flaky-unexplained" if base.fails else "not-reproduced"

    def to_dict(self):
        def trial(t):
            return {"axis": t.axis, "phase": t.phase, "condition": asdict(t.condition),
                    "description": t.condition.describe(), "runs": t.n, "failures": t.fails,
                    "errors": sorted({o.type for o in t.outcomes if o.type})}

        return {
            "schema": 1, "test": self.nodeid, "project": self.project, "verdict": self.verdict,
            "causes": [{"axis": c.axis, "title": c.title, "p_value": c.p_value,
                        "matches_ci": c.matches_ci, "same_message": c.same_message, "failing": trial(c.failing),
                        "passing": trial(c.passing),
                        "reproduce": ["shakedown", "run", self.nodeid, *c.failing.condition.flags()]}
                       for c in self.causes],
            "trials": [trial(t) for t in self.trials], "skipped": self.skipped,
            "runs": self.runs, "seconds": round(self.seconds, 1),
            "out_of_budget": self.out_of_budget, "ci": self.ci, "explanation": self.explanation,
        }


class OutOfBudget(Exception):
    pass


def ddmin(items, triggers):
    """Smallest sublist for which `triggers` still holds (Zeller's ddmin)."""
    parts = 2
    while len(items) >= 2:
        size = -(-len(items) // parts)
        chunks = [items[i:i + size] for i in range(0, len(items), size)]
        for i, chunk in enumerate(chunks):
            if triggers(chunk):
                items, parts = chunk, 2
                break
            rest = [x for j, c in enumerate(chunks) if j != i for x in c]
            if len(chunks) > 2 and triggers(rest):
                items, parts = rest, max(parts - 1, 2)
                break
        else:
            if parts >= len(items):
                break
            parts = min(parts * 2, len(items))
    return items


class Doctor:
    def __init__(self, runner: Runner, nodeid, ci=None, confirm=10, screen=3, seeds=20,
                 sweep=500, budget=600.0, exhaustive=False, axes=None, suite=(), log=lambda message: None):
        self.runner, self.nodeid, self.ci = runner, nodeid, ci
        self.confirm_n, self.screen_n, self.seeds = confirm, screen, seeds
        self.sweep, self.budget, self.exhaustive, self.suite, self.log = sweep, budget, exhaustive, suite, log
        self.axes = list(axes or AXES)
        self.trials: list[Trial] = []
        self.causes: list[Cause] = []
        self.skipped: list[str] = []

    # -- running -----------------------------------------------------------
    def sample(self, axis, phase, cond, n):
        trial = Trial(axis, phase, cond)
        self.trials.append(trial)
        for _ in range(n):
            self.add_run(trial)
        self.log(f"  {trial.fails}/{trial.n} failed  {cond.describe()}")
        return trial

    def add_run(self, trial):
        if time.monotonic() - self.started > self.budget:
            raise OutOfBudget
        trial.outcomes.append(self.runner.run(self.nodeid, trial.condition))

    def diagnose(self) -> Diagnosis:
        self.started = time.monotonic()
        out_of_budget = False
        try:
            self.log("baseline")
            self.base = self.sample("baseline", "baseline", Condition(), self.confirm_n)
            for axis in self.axes:
                self.log(AXES[axis].lower())
                cause = getattr(self, f"_try_{axis}")()
                if cause:
                    self.causes.append(cause)
                    clean = cause.failing.rate == 1 and cause.passing.rate == 0
                    if clean and cause.matches_ci is not False and cause.same_message is not False \
                            and not self.exhaustive:
                        break
        except OutOfBudget:
            out_of_budget = True
            self.log("time budget used up")
        self.causes.sort(key=lambda c: (c.matches_ci is False, c.same_message is False, c.p_value))
        return Diagnosis(self.nodeid, str(self.runner.project), self.trials, self.causes,
                         self.skipped, self.runner.runs, time.monotonic() - self.started,
                         out_of_budget, self.ci)

    # -- deciding ----------------------------------------------------------
    def confirm(self, axis, high: Condition, low: Condition):
        """Fresh runs only, so picking the most extreme screen result can't fool us.

        The two sides alternate, so something that changes meanwhile (say, the
        network going down) affects both instead of looking like a cause.
        """
        self.log("  confirming with fresh runs")
        failing, passing = Trial(axis, "confirm-fail", high), Trial(axis, "confirm-pass", low)
        self.trials += [failing, passing]
        for i in range(self.confirm_n):
            for trial in (failing, passing):
                self.add_run(trial)
            if i == self.confirm_n // 2 and failing.fails <= passing.fails:
                return None  # cannot become significant any more
        for trial in (failing, passing):
            self.log(f"  {trial.fails}/{trial.n} failed  {trial.condition.describe()}")
        p = fisher_greater(failing.fails, failing.n, passing.fails, passing.n)
        if p > ALPHA / len(AXES):  # Bonferroni: one test per axis
            return None
        return Cause(axis, failing, passing, p, *self.compare(failing))

    def compare(self, trial):
        """(same type, same message) as the CI failure, in at least one of these runs."""
        ci = self.ci or {}
        found = set()
        for o in trial.outcomes:
            if o.failed:
                kind = "Timeout" if error_type(o.message) == "Timeout" else o.type
                found.add(same_error(ci.get("error_type"), ci.get("message"), kind, o.message))
        if found <= {None}:
            return None, None
        return bool(found & {"same", "type"}), "same" in found

    def same_as_ci(self, trial):
        return self.compare(trial)[0]

    def by_rate(self, axis, conditions):
        """Axes where the same setting can pass or fail: compare failure rates."""
        trials = [self.sample(axis, "screen", c, self.screen_n) for c in conditions]
        trials.append(self.base)
        high = max(trials, key=lambda t: t.rate)
        low = min(trials, key=lambda t: t.rate)
        if high.rate == low.rate:
            return None
        return self.confirm(axis, high.condition, low.condition)

    def by_value(self, axis, conditions):
        """Axes where one value should fix the result: look for a pass and a fail."""
        failed = passed = None
        for cond in conditions:
            if self.sample(axis, "screen", cond, 1).fails:
                failed = failed or cond
            else:
                passed = passed or cond
            if failed and passed:
                return self.confirm(axis, failed, passed)
        return None

    # -- the axes ----------------------------------------------------------
    def _try_order(self):
        collected = self.runner.collect(self.suite)
        if self.nodeid not in collected:
            self.skipped.append("order: the test is not part of the collected suite")
            return None
        others = [n for n in collected if n != self.nodeid]
        before = collected[:collected.index(self.nodeid)]
        known = set(others)
        ci_order = [n for n in (self.ci or {}).get("ran_before", []) if n in known]
        # Shuffles matter because one test can clean up what another left behind.
        rng = random.Random(0)
        shuffled = [rng.sample(others, len(others)) for _ in range(SHUFFLES)]
        prefixes = []
        for prefix in (ci_order, before, others, *shuffled):
            if prefix and prefix not in prefixes:
                prefixes.append(prefix)

        # A test that always fails alone may instead *need* an earlier test.
        needs_setup = self.base.rate == 1
        for prefix in prefixes:
            runs = 1 if prefix in shuffled else self.screen_n
            try:
                trial = self.sample("order", "screen", Condition(after=tuple(prefix)), runs)
            except NotReached as exc:
                self.trials.pop()
                self.skipped.append(f"order: {str(exc).splitlines()[0]}")
                break
            if (trial.fails == trial.n) if needs_setup else (trial.rate <= self.base.rate):
                continue

            def flips(subset):
                cond = Condition(after=tuple(subset))
                try:
                    results = [self.sample("order", "screen", cond, 1).fails for _ in range(2)]
                except NotReached:
                    self.trials.pop()
                    return False
                return not all(results) if needs_setup else any(results)

            self.log("  narrowing down which test matters")
            culprit = Condition(after=tuple(ddmin(prefix, flips)))
            pair = (Condition(), culprit) if needs_setup else (culprit, Condition())
            cause = self.confirm("order", *pair)
            if cause:
                return cause
        return None

    def _try_hash(self):
        return self.by_value("hash", [Condition(hash_seed=s) for s in range(self.seeds)])

    def _try_rng(self):
        seeds = list(range(self.seeds))
        if self.ci and self.ci.get("randomly_seed") is not None:
            seeds.insert(0, self.ci["randomly_seed"])
        cause = self.by_value("rng", [Condition(rng_seed=s) for s in seeds])
        if cause or len({t.fails for t in self.trials if t.axis == "rng" and t.phase == "screen"}) > 1:
            return cause
        # Rare failures need far more seeds than fresh processes can afford.
        results = self.runner.sweep_seeds(self.nodeid, self.seeds, self.seeds + self.sweep,
                                          seconds=self.budget / 4)
        self.log(f"  swept {len(results)} more seeds in one process")
        failing = next((s for s, failed in results.items() if failed), None)
        passing = next((s for s, failed in results.items() if not failed), None)
        if failing is None or passing is None:
            return None
        return self.confirm("rng", Condition(rng_seed=failing), Condition(rng_seed=passing))

    def _try_clock(self):
        if not self.runner.has["time_machine"]:
            self.skipped.append("clock: install time-machine in the project's environment")
            return None
        clocks = [ORDINARY_CLOCK, *CLOCKS]
        if self.ci and self.ci.get("failed_at"):
            clocks.insert(0, self.ci["failed_at"])
        return self.by_value("clock", [Condition(clock=c) for c in clocks])

    def _try_tz(self):
        return self.by_rate("tz", [Condition(tz=z) for z in ZONES])

    def _try_network(self):
        return self.by_rate("network", [Condition(network="block"), Condition(network="2")])

    def _try_threads(self):
        return self.by_rate("threads", [Condition(thread_delay=0.3)])

    def _try_io(self):
        return self.by_rate("io", [Condition(io_delay=0.3)])

    def _try_copies(self):
        # Four runs are likelier to contain a failure than one, for any flaky test.
        # So compare with four runs as well, just not at the same time.
        together, in_turn = Condition(copies=4), Condition(copies=4, in_turn=True)
        if not self.sample("copies", "screen", together, self.screen_n).fails:
            return None
        return self.confirm("copies", together, in_turn)

    def _try_pauses(self):
        if self.base.rate == 1:
            return None
        calls = self.runner.calls(self.nodeid)
        if not calls:
            self.skipped.append("pauses: the test calls no function of the project")
            return None

        def breaks(points):
            cond = Condition(pause_at=tuple(points))
            for _ in range(2):
                trial = self.sample("pauses", "screen", cond, 1)
                # A pause can also break a test in ways that never happen in CI, such as a hang.
                if not trial.fails or self.same_as_ci(trial) is False:
                    return False
            return True

        # Slowing both sides of a race equally hides it, and the two sides are
        # usually called close together. So put neighbours in different groups.
        groups = -(-len(calls) // PAUSE_GROUP)
        for group in (calls[i::groups] for i in range(groups)):
            if breaks(group):
                self.log("  narrowing down which function matters")
                culprit = Condition(pause_at=tuple(ddmin(group, breaks)))
                # Watching for the function also takes time. A pause of 0 seconds
                # keeps that the same on both sides.
                cause = self.confirm("pauses", culprit, replace(culprit, pause=0))
                if cause:
                    return cause
        return None

    def _try_load(self):
        return self.by_rate("load", [Condition(load=2 * (os.cpu_count() or 2))])
