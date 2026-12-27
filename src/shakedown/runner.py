"""Runs one test in a fresh pytest subprocess under one set of conditions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

PROBE_DIR = Path(__file__).parent / "probe"


class ShakedownError(Exception):
    """A problem the user has to fix; shown without a traceback."""


class NotReached(ShakedownError):
    """The run ended before the test itself began, so it says nothing about the test."""


@dataclass(frozen=True)
class Condition:
    """Everything that is deliberately changed for a run. Default: nothing."""

    hash_seed: int | None = None
    rng_seed: int | None = None
    clock: str | None = None
    tz: str | None = None
    network: str | None = None  # "block", or seconds of added latency
    thread_delay: float | None = None
    io_delay: float | None = None
    pause_at: tuple[str, ...] = ()  # functions, as "path.py:qualified.name"
    pause: float = 0.2  # seconds, on entry to each of them
    copies: int = 1
    in_turn: bool = False  # run the copies one after another instead of at once
    load: int = 0
    after: tuple[str, ...] = ()

    def flags(self) -> list[str]:
        out = []
        for name in ("hash_seed", "rng_seed", "clock", "tz", "network", "thread_delay", "io_delay"):
            value = getattr(self, name)
            if value is not None:
                out += ["--" + name.replace("_", "-"), str(value)]
        if self.copies > 1:
            out += ["--copies", str(self.copies)] + ["--in-turn"] * self.in_turn
        if self.load:
            out += ["--load", str(self.load)]
        for point in self.pause_at:
            out += ["--pause-at", point]
        if self.pause_at:
            out += ["--pause", str(self.pause)]
        for node in self.after:
            out += ["--after", node]
        return out

    def describe(self) -> str:
        parts = []
        if self.hash_seed is not None:
            parts.append(f"PYTHONHASHSEED={self.hash_seed}")
        if self.rng_seed is not None:
            parts.append(f"random seed {self.rng_seed}")
        if self.clock:
            parts.append(f"clock at {self.clock}")
        if self.tz:
            parts.append(f"TZ={self.tz}")
        if self.network:
            parts.append("network blocked" if self.network == "block"
                         else f"network +{self.network}s latency")
        if self.thread_delay:
            parts.append(f"threads start {self.thread_delay}s late")
        if self.io_delay:
            parts.append(f"sockets and pipes answer {self.io_delay}s late")
        if self.pause_at:
            where = self.pause_at[0] if len(self.pause_at) == 1 else f"{len(self.pause_at)} functions"
            parts.append(f"{self.pause}s pause on entering {where}")
        if self.copies > 1:
            parts.append(f"{self.copies} copies " + ("in turn" if self.in_turn else "at once"))
        if self.load:
            parts.append(f"CPU load ({self.load} busy processes)")
        if self.after:
            parts.append(f"after {self.after[0]}" if len(self.after) == 1
                         else f"after {len(self.after)} other tests")
        return ", ".join(parts) or "alone, nothing changed"


@dataclass(frozen=True)
class Outcome:
    failed: bool
    type: str | None = None
    message: str | None = None


@contextmanager
def cpu_load(count):
    procs = []
    try:
        for _ in range(count):
            procs.append(subprocess.Popen([sys.executable, "-c", "while True: pass"]))
        yield
    finally:
        for proc in procs:
            proc.kill()
        for proc in procs:
            proc.wait()


class Runner:
    def __init__(self, project=".", python=None, timeout=120.0):
        self.project = Path(project).resolve()
        if not self.project.is_dir():
            raise ShakedownError(f"no such project folder: {self.project}")
        self.python = python or sys.executable
        self.timeout = timeout
        self.runs = 0
        probe = (
            "import importlib.util as u, json;"
            "print(json.dumps({m: u.find_spec(m) is not None for m in"
            " ['pytest','xdist','pytest_cov','pytest_rerunfailures','time_machine']}))"
        )
        try:
            found = subprocess.run([self.python, "-c", probe], capture_output=True, text=True,
                                   cwd=self.project, check=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ShakedownError(f"cannot run Python interpreter {self.python}: {exc}") from exc
        self.has = json.loads(found.stdout.strip().splitlines()[-1])
        if not self.has["pytest"]:
            raise ShakedownError(f"pytest is not installed for {self.python}")

    def _spawn(self, targets, select, cond, out, collect_only=False, sweep=None, sweep_seconds=0,
               record_calls=False):
        env = dict(os.environ)
        for name in ("PYTHONHASHSEED", "PYTEST_ADDOPTS"):
            env.pop(name, None)
        if cond.hash_seed is not None:
            env["PYTHONHASHSEED"] = str(cond.hash_seed)
        if cond.tz:
            env["TZ"] = cond.tz
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(PROBE_DIR), env.get("PYTHONPATH")) if p)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["SHAKEDOWN_PROBE"] = json.dumps({
            "out": str(out), "select": select, "rng_seed": cond.rng_seed, "clock": cond.clock,
            "network": cond.network, "thread_delay": cond.thread_delay,
            "io_delay": cond.io_delay,
            "victim": select[-1] if select else None,
            "sweep": sweep, "sweep_seconds": sweep_seconds,
            "record_calls": record_calls, "pause_at": cond.pause_at, "pause": cond.pause,
            "project": str(self.project), "packages": self.packages(),
        })
        # The explicit rootdir keeps test ids the same whichever files are named.
        cmd = [self.python, "-m", "pytest", "-q", "--rootdir", str(self.project), "-p", "shakedown_probe",
               "-p", "no:cacheprovider", "-p", "no:randomly", "-p", "no:random_order"]
        # Neutralise project options that would hide or distort a single failure.
        if self.has["xdist"]:
            cmd += ["-n", "0"]
        if self.has["pytest_cov"]:
            cmd += ["--no-cov"]
        if self.has["pytest_rerunfailures"]:
            cmd += ["--reruns", "0"]
        if collect_only:
            cmd.append("--collect-only")
        return subprocess.Popen(cmd + targets, cwd=self.project, env=env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)

    def packages(self):
        """Top-level packages of the project, to recognise an installed copy of it."""
        roots = [self.project, self.project / "src", self.project / "lib"]
        return sorted({p.parent.name for root in roots if root.is_dir() for p in root.glob("*/__init__.py")}
                      - {"tests", "test"})

    def _finish(self, proc, out, extra_time=0):
        """Return (probe result or None on timeout, console text)."""
        try:
            text = proc.communicate(timeout=self.timeout + extra_time)[0].decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            return None, ""
        if not out.exists():
            return {}, text
        return json.loads(out.read_text(encoding="utf-8")), text

    def collect(self, targets=()):
        with tempfile.TemporaryDirectory(prefix="shakedown-") as tmp:
            out = Path(tmp) / "collect.json"
            result, text = self._finish(
                self._spawn(list(targets), None, Condition(), out, collect_only=True), out)
        if result is None:
            raise ShakedownError("collecting the tests timed out")
        if not result.get("collected"):
            raise ShakedownError("pytest collected no tests. Its output:\n" + text[-1500:])
        return result["collected"]

    def run(self, nodeid, cond=Condition()) -> Outcome:
        """Run `nodeid` once. With copies > 1, it fails if any copy fails."""
        if cond.in_turn:
            single = replace(cond, copies=1, in_turn=False)
            outcomes = [self.run(nodeid, single) for _ in range(cond.copies)]
            return next((o for o in outcomes if o.failed), outcomes[0])
        select = [*cond.after, nodeid]
        files = list(dict.fromkeys(n.split("::")[0] for n in select))
        if len(files) > 100:  # Windows caps command lines at 32k characters
            files = []
        self.runs += 1
        with tempfile.TemporaryDirectory(prefix="shakedown-") as tmp, cpu_load(cond.load):
            outs = [Path(tmp) / f"{i}.json" for i in range(cond.copies)]
            procs = [self._spawn(files, select, cond, out) for out in outs]
            try:
                results = [(*self._finish(p, o), Path(f"{o}.started").exists())
                           for p, o in zip(procs, outs)]
            finally:
                for proc in procs:
                    if proc.poll() is None:
                        _kill_tree(proc)
        outcomes = [self._outcome(nodeid, *r) for r in results]
        return next((o for o in outcomes if o.failed), outcomes[0])

    def sweep_seeds(self, nodeid, start, stop, seconds=60):
        """Quickly try many random seeds in one process: {seed: failed}. Only a hint."""
        self.runs += 1
        with tempfile.TemporaryDirectory(prefix="shakedown-") as tmp:
            out = Path(tmp) / "sweep.json"
            proc = self._spawn([nodeid.split("::")[0]], [nodeid], Condition(), out,
                               sweep=[start, stop], sweep_seconds=seconds)
            result, _ = self._finish(proc, out, extra_time=seconds)
        return {int(seed): failed for seed, failed in (result or {}).get("sweep", {}).items()}

    def calls(self, nodeid):
        """The project's own functions that the test calls, in order of first call."""
        self.runs += 1
        with tempfile.TemporaryDirectory(prefix="shakedown-") as tmp:
            out = Path(tmp) / "calls.json"
            proc = self._spawn([nodeid.split("::")[0]], [nodeid], Condition(), out, record_calls=True)
            result, _ = self._finish(proc, out)
        return (result or {}).get("calls", [])

    def _outcome(self, nodeid, result, text, started):
        if result is None:
            if not started:
                raise NotReached(f"the tests before {nodeid} took over {self.timeout:g}s; raise --timeout")
            return Outcome(True, "Timeout", f"no result after {self.timeout:g}s")
        if not result:
            if not started:
                raise NotReached(f"pytest stopped before it reached {nodeid}:\n{text[-1500:]}")
            return Outcome(True, "Crash", text[-500:])
        entry = result["outcomes"].get(nodeid)
        if entry is None:
            detail = "\n".join(result["collect_errors"]) or text[-1500:]
            raise ShakedownError(f"pytest did not run {nodeid}. Check the test id.\n{detail}")
        if entry["outcome"] == "skipped":
            raise ShakedownError(f"{nodeid} is skipped or xfailed here, so it cannot be diagnosed")
        return Outcome(entry["outcome"] == "failed", entry["type"], entry["message"])


def _kill_tree(proc):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()
    proc.communicate()
