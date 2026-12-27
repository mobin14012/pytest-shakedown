"""Reads pytest's output in a CI log: which tests failed, and under what conditions."""
from __future__ import annotations

import re

_STAMP = re.compile(r"^\ufeff?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?Z ?")
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_WORD = r"(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS|RERUN)"
_SUMMARY = re.compile(r"^(FAILED|ERROR|RERUN) (\S+\.py::.+?)(?: - (.*))?$")
_VERBOSE = re.compile(rf"^(\S+\.py::.+?)(?: <- \S+)? {_WORD}\b.*\[ *\d+%\]$")
# '<- file.py' says where an inherited test was written. Some plugins print the name and result once more.
_XDIST = re.compile(rf"^\[(gw\d+)\] \[ *\d+%\] {_WORD} (\S+\.py::.+?)(?: <- \S+)?\s*(?:\[ *\d+%\]|\3 \[[A-Z]+\].*)?$")
_SEED = re.compile(r"Using --randomly-seed=(\d+)")
_PLATFORM = re.compile(r"^platform (\S+) -- Python (\S+?),")
_SESSION = re.compile(r"^=+ test session starts")
_SECTION = re.compile(r"^=+ (.+?) =+$")
_HEADER = re.compile(r"^(?![_ ]+$)_+ (?:ERROR at (?:setup|teardown) of )?(\S.*?) _+$")
_ERROR_TYPE = re.compile(r"^((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)(?:[:(]|$)")
_PLACE = re.compile(r"^(\S+\.py):\d+: ?((?:[A-Za-z_]\w*\.)*[A-Za-z_]\w*)?$")
_SHORT_PLACE = re.compile(r"^(\S+\.py):\d+: in (\S+)$")  # pytest --tb=short
_LIBRARY = re.compile(r"site-packages|dist-packages|[\\/]lib[\\/]python\d|^<|(?:^|[\\/])\.(?:venv|tox|nox)[\\/]")
# Without a summary, nothing but the runner's own words or the final count ends the last traceback.
_AFTER = re.compile(r"^##\[|^\d+ (?:failed|passed|error|skipped).* in [\d.]+s\b")

TRACEBACK_LINES = 80


def error_type(message):
    """'ValueError: x' -> 'ValueError'; 'assert 1 == 2' -> 'AssertionError'."""
    if not message:
        return None
    if message.startswith("assert "):
        return "AssertionError"
    match = _ERROR_TYPE.match(message)
    return match.group(1).rsplit(".", 1)[-1] if match else None


def parse_log(text):
    """Every test that failed in one job log, with the conditions it ran under.

    `retried` marks tests that failed and then passed when pytest itself ran them again.
    """
    sessions = [[]]
    for raw in text.splitlines():
        stamp = _STAMP.match(raw)
        when = stamp.group(1) + "+00:00" if stamp else None
        line = _ANSI.sub("", raw[stamp.end():] if stamp else raw).rstrip()
        if _SESSION.match(line):
            sessions.append([])
        sessions[-1].append((when, line))
    failures = {}
    for session in sessions:
        failures.update(_parse_session(session))
    for failure in failures.values():
        failure["failed_together"] = sum(not f["retried"] for f in failures.values()) or 1
    return list(failures.values())


def _parse_session(lines):
    platform = python = seed = None
    order, seen_at, failed, again = [], {}, {}, {}
    blocks, block = [], None
    for when, line in lines:
        if match := _HEADER.match(line):
            block = []
            blocks.append((match.group(1), when, block))
            continue
        if _SECTION.match(line) or _SUMMARY.match(line) or _AFTER.match(line):
            block = None
        elif block is not None:
            block.append(line)
        if match := _PLATFORM.match(line):
            platform, python = match.groups()
        elif match := _SEED.search(line):
            seed = int(match.group(1))
        elif match := _SUMMARY.match(line):
            word, nodeid, message = match.groups()
            (again if word == "RERUN" else failed)[_same_everywhere(nodeid)] = (when, message)
        elif match := _XDIST.match(line) or _VERBOSE.match(line):
            if match.re is _XDIST:
                worker, word, nodeid = match.groups()
            else:
                worker, (nodeid, word) = None, match.groups()
            nodeid = _same_everywhere(nodeid)
            if word == "RERUN":
                again.setdefault(nodeid, (when, None))
                continue
            order.append((worker, nodeid))
            seen_at[nodeid] = when
            if word in ("FAILED", "ERROR"):
                failed.setdefault(nodeid, (when, None))
    if not failed:
        # Some projects switch the summary off. The tracebacks still name the tests.
        failed = {_named_by(name, block): (when, None) for name, when, block in blocks}
        failed.pop(None, None)

    result = {}
    for nodeid, (when, message) in [*failed.items(), *((n, w) for n, w in again.items() if n not in failed)]:
        worker = next((w for w, n in order if n == nodeid), None)
        mine = [n for w, n in order if w == worker]
        traceback = _traceback(nodeid, blocks)
        if not message and traceback:
            message = _message(traceback)
        result[nodeid] = {
            "test": nodeid, "message": message, "error_type": error_type(message),
            "failed_at": seen_at.get(nodeid) or when, "platform": platform, "python": python,
            "randomly_seed": seed,
            "ran_before": mine[:mine.index(nodeid)] if nodeid in mine else [],
            "traceback": traceback, "retried": nodeid not in failed,
        }
    return result


def _same_everywhere(nodeid):
    """Windows writes '..\\tests\\test_a.py::test_x' where others write '../tests/test_a.py::test_x'."""
    file, colons, name = nodeid.partition("::")
    return file.replace("\\", "/") + colons + name


def _traceback(nodeid, blocks):
    """The block pytest printed for this test: headed by its name, without the file."""
    file, _, name = nodeid.partition("::")
    found = [lines for header, _, lines in blocks if header == name.replace("::", ".")]
    # Tests in different files can share a name; the right one mentions its file.
    base = file.rsplit("/", 1)[-1]
    found.sort(key=lambda lines: not any(base in line for line in lines))
    return "\n".join(found[0][-TRACEBACK_LINES:]).strip("\n") if found else None


def _named_by(header, lines):
    """'TestX.test_y[a.b]' and its traceback -> 'tests/test_a.py::TestX::test_y[a.b]'."""
    name, bracket, parameters = header.partition("[")
    if not re.fullmatch(r"(?:\w+\.)*test\w*", name):
        return None
    # A short traceback names the function of every place, so the test's own can be found.
    # Otherwise it is the first place outside of libraries: pytest starts at the test.
    places = [(m.group(1), m.re is _SHORT_PLACE and m.group(2) == name.rsplit(".", 1)[-1])
              for line in lines if (m := _SHORT_PLACE.match(line) or _PLACE.match(line))
              and not _LIBRARY.search(m.group(1))]
    if not places:
        return None
    file = max(places, key=lambda place: place[1])[0]
    return _same_everywhere(f"{file}::{name.replace('.', '::')}{bracket}{parameters}")


def _message(traceback):
    """What pytest's summary would have said, taken from the end of the traceback."""
    lines = traceback.splitlines()
    ends = [i for i, line in enumerate(lines) if (m := _PLACE.match(line)) and m.group(2)]
    if not ends:
        return None
    said = []
    for line in reversed(lines[:ends[-1]]):
        if line.startswith("E  "):
            said.append(line[1:].strip())
        elif said:
            break
    return said[-1] if said else _PLACE.match(lines[ends[-1]]).group(2)
