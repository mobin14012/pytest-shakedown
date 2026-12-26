"""Runs inside the container: set up one project as it was in 2020, diagnose one test."""
import json
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

from shakedown.engine import AXES, Doctor
from shakedown.runner import Runner, ShakedownError

case = json.loads(sys.argv[1])
project = Path("project")
python = str(Path("venv/bin/python").absolute())
# The study ran in 2020; newer releases of dependencies would break these projects.
PIP = ["uv", "pip", "install", "-q", "--python", python, "--exclude-newer", "2020-12-31"]


PACKAGES = {"Bio": "biopython", "yaml": "pyyaml", "cv2": "opencv-python-headless", "PIL": "pillow",
            "sklearn": "scikit-learn", "bs4": "beautifulsoup4", "dateutil": "python-dateutil",
            "serial": "pyserial", "git": "gitpython", "attr": "attrs", "OpenSSL": "pyopenssl"}


def sh(cmd, cwd=None, timeout=240):
    try:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 1, "", "timed out")


def online():
    for _ in range(20):
        try:
            for host in ("github.com", "pypi.org"):
                socket.create_connection((host, 443), timeout=5).close()
            return True
        except OSError:
            time.sleep(6)
    return False


def finish(**result):
    if not online():  # our own connection broke, so the result means nothing
        result = {"status": "offline", "detail": "no internet connection"}
    print("RESULT " + json.dumps(result), flush=True)
    raise SystemExit


def install():
    sh(["uv", "venv", "-q", "--python", "3.8", "venv"])
    base = sh([*PIP, "pytest", "time-machine", "pytest-cov", "setuptools", "wheel", "mock"])
    if base.returncode:
        finish(status="setup-failed", detail=base.stderr[-300:])
    for name in sorted(project.glob("*requirement*.txt")) + sorted(project.glob("requirements/*.txt")):
        sh([*PIP, "-r", str(name.relative_to(project))], cwd=project)
    for extra in ("[test]", "[tests]", "[testing]", "[dev]"):
        done = sh([*PIP, "-e", "." + extra], cwd=project)
        if done.returncode:
            break
    if done.returncode:
        sh([*PIP, "-e", "."], cwd=project)
    sh([*PIP, "pytest>=6", "pytest-mock"])  # some projects pin one too old for the plugin


def collect(test):
    """Collect the test's file, adding packages the project forgot to declare."""
    tried = set()
    for _ in range(8):
        done = sh([python, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider",
                   test.split("::")[0]], cwd=project)
        missing = re.search(r"No module named '([\w]+)", done.stdout + done.stderr)
        if not missing or missing.group(1) in tried:
            return done
        tried.add(missing.group(1))
        sh([*PIP, PACKAGES.get(missing.group(1), missing.group(1))])
    return done


if not online():
    finish()
project.mkdir()
for cmd in (["git", "init", "-q"], ["git", "remote", "add", "origin", case["url"]],
            ["git", "fetch", "-q", "--depth", "1", "origin", case["commit"]],
            ["git", "checkout", "-q", "FETCH_HEAD"]):
    got = sh(cmd, cwd=project)
    if got.returncode:
        finish(status="gone", detail=got.stderr[-200:])
install()
test = case["test"]
if test.startswith("/"):  # the study lost the folder of some tests; it is usually unambiguous
    name, _, rest = test[1:].partition("::")
    matches = [p.relative_to(project).as_posix() for p in project.rglob(name)]
    if len(matches) != 1:
        finish(status="setup-failed", detail=f"{len(matches)} files are called {name}")
    test = f"{matches[0]}::{rest}"
collected = collect(test)
try:
    runner = Runner(project, python, timeout=60)
    if test not in runner.collect([test.split("::")[0]]):
        finish(status="setup-failed", detail=(collected.stdout + collected.stderr)[-400:])
    # The load axis would disturb the other containers.
    axes = case.get("axes") or [a for a in AXES if a != "load"]
    diagnosis = Doctor(runner, test, axes=axes, budget=case["budget"]).diagnose()
except ShakedownError as exc:
    finish(status="setup-failed", detail=str(exc)[-400:])
finish(status="diagnosed", diagnosis=diagnosis.to_dict())
