import json
import os
import subprocess
import sys
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shakedown import check, ci, cli, explain, logs, report
from shakedown.engine import Doctor, ddmin
from shakedown.runner import Condition, Outcome, ShakedownError, NotReached
from shakedown.stats import fisher_greater, wilson


# -- statistics ------------------------------------------------------------
def test_fisher_known_values():
    assert fisher_greater(10, 10, 0, 10) == pytest.approx(1 / 184756)
    assert fisher_greater(3, 4, 1, 4) == pytest.approx(17 / 70)
    assert fisher_greater(0, 10, 0, 10) == 1


def test_wilson_known_value():
    assert wilson(10, 10)[0] == pytest.approx(0.7225, abs=1e-3)
    assert wilson(0, 0) == (0.0, 1.0)


@pytest.mark.parametrize("culprits", [{3}, {0, 19}, {4, 5, 11}])
def test_ddmin_finds_exactly_the_culprits(culprits):
    assert set(ddmin(list(range(20)), lambda s: culprits <= set(s))) == culprits


# -- diagnosis logic, with a simulated test ----------------------------------
class FakeRunner:
    project = "fake"
    has = {"time_machine": True}

    def __init__(self, fails, error="AssertionError", suite=("t.py::a", "t.py::victim")):
        self.fails, self.error, self.suite, self.runs = fails, error, list(suite), 0

    def collect(self, targets):
        return self.suite

    def calls(self, nodeid):
        return [f"app.py:f{i}" for i in range(30)]

    def sweep_seeds(self, nodeid, start, stop, seconds):
        return {s: self.fails(Condition(rng_seed=s)) for s in range(start, stop)}

    def run(self, nodeid, cond):
        self.runs += 1
        failed = self.fails(cond)
        return Outcome(failed, self.error if failed else None, "boom" if failed else None)


def diagnose(fails, **kwargs):
    error = kwargs.pop("error", "AssertionError")
    suite = kwargs.pop("suite", ("t.py::a", "t.py::victim"))
    return Doctor(FakeRunner(fails, error, suite), "t.py::victim", **kwargs).diagnose()


def test_stable_test_gets_no_cause():
    assert diagnose(lambda c: False).verdict == "not-reproduced"


def test_always_failing_test_is_not_called_flaky():
    assert diagnose(lambda c: True).verdict == "always-fails"


def test_pause_search_names_the_function():
    d = diagnose(lambda c: "app.py:f17" in c.pause_at and c.pause > 0)
    assert d.causes[0].axis == "pauses"
    assert d.causes[0].failing.condition.pause_at == ("app.py:f17",)


def test_race_that_is_hidden_when_both_sides_are_slowed():
    d = diagnose(lambda c: "app.py:f17" in c.pause_at and "app.py:f18" not in c.pause_at and c.pause > 0)
    assert d.causes[0].failing.condition.pause_at == ("app.py:f17",)


def test_slowdown_from_watching_is_not_blamed_on_a_function():
    assert not diagnose(lambda c: bool(c.pause_at), axes=["pauses"]).causes


def test_two_polluters_are_both_named():
    suite = [f"t.py::t{i}" for i in range(12)] + ["t.py::victim"]
    d = diagnose(lambda c: {"t.py::t2", "t.py::t9"} <= set(c.after), suite=suite)
    assert d.causes[0].axis == "order"
    assert set(d.causes[0].failing.condition.after) == {"t.py::t2", "t.py::t9"}


def test_polluter_hidden_by_a_later_cleaner():
    def fails(c):  # t3 breaks things, t7 repairs them
        order = list(c.after)
        return "t.py::t3" in order and "t.py::t7" not in order[order.index("t.py::t3"):]

    d = diagnose(fails, suite=[f"t.py::t{i}" for i in range(10)] + ["t.py::victim"])
    assert d.causes[0].failing.condition.after == ("t.py::t3",)


def test_test_that_needs_an_earlier_one():
    d = diagnose(lambda c: "t.py::a" not in c.after)
    assert d.causes[0].axis == "order"
    assert d.causes[0].passing.condition.after == ("t.py::a",)


def test_unrelated_noise_rarely_gets_blamed():
    import random
    rng = random.Random(1)
    blamed = sum(bool(diagnose(lambda c: rng.random() < 0.5).causes) for _ in range(300))
    assert blamed / 300 < 0.05


def test_ci_time_is_tried_and_error_compared():
    when = "2025-03-09T07:00:00+00:00"
    case = {"failed_at": when, "error_type": "ValueError"}
    same = diagnose(lambda c: c.clock == when, ci=case, error="ValueError")
    assert (same.causes[0].axis, same.causes[0].matches_ci) == ("clock", True)
    other = diagnose(lambda c: c.clock == when, ci=case, error="KeyError")
    assert other.causes[0].matches_ci is False


def test_search_goes_on_when_the_message_differs_from_ci():
    class Two(FakeRunner):
        def run(self, nodeid, cond):
            message = "bad hash order" if cond.hash_seed == 1 else "seed gave no result" if cond.rng_seed == 2 else None
            return Outcome(bool(message), "AssertionError" if message else None, message)

    ci = {"error_type": "AssertionError", "message": "AssertionError: seed gave no result"}
    causes = Doctor(Two(None), "t.py::victim", ci=ci, axes=["hash", "rng"]).diagnose().causes
    assert [(c.axis, c.matches_ci, c.same_message) for c in causes] == [("rng", True, True), ("hash", True, False)]


def test_ci_order_is_tried_first():
    suite = ["t.py::a", "t.py::b", "t.py::victim"]
    d = diagnose(lambda c: "t.py::b" in c.after, suite=suite, ci={"ran_before": ["t.py::b", "gone.py::x"]})
    first = next(t for t in d.trials if t.axis == "order")
    assert first.condition.after == ("t.py::b",)


def test_rare_seed_is_found_by_the_sweep():
    d = diagnose(lambda c: c.rng_seed == 321)
    assert d.causes[0].failing.condition.rng_seed == 321


def test_slow_suite_is_skipped_not_blamed():
    class Slow(FakeRunner):
        def run(self, nodeid, cond):
            if cond.after:
                raise NotReached("too slow")
            return super().run(nodeid, cond)

    d = Doctor(Slow(lambda c: False), "t.py::victim").diagnose()
    assert not d.causes and "too slow" in d.skipped[0]


def test_copies_are_not_blamed_for_plain_flakiness():
    import random
    rng = random.Random(3)

    def fails(cond):  # each copy fails 30% of the time, whether alone or not
        return any(rng.random() < 0.3 for _ in range(cond.copies))

    blamed = sum(bool(diagnose(fails, axes=["copies"]).causes) for _ in range(200))
    assert blamed / 200 < 0.03


def test_pauses_look_for_the_failure_seen_in_ci():
    class Hangs(FakeRunner):  # a pause in f1 makes the test hang, one in f2 breaks it like in CI
        def run(self, nodeid, cond):
            if "app.py:f1" in cond.pause_at and cond.pause:
                return Outcome(True, "Timeout", "no result after 120s")
            return super().run(nodeid, cond)

    def found(ci):
        fake = Hangs(lambda c: "app.py:f2" in c.pause_at and bool(c.pause))
        cause = Doctor(fake, "t.py::victim", axes=["pauses"], ci=ci).diagnose().causes[0]
        return cause.failing.condition.pause_at, cause.matches_ci

    assert found({"error_type": "AssertionError"}) == (("app.py:f2",), True)
    assert found({"error_type": "Timeout"}) == (("app.py:f1",), True)


def test_colliding_copies_are_found():
    d = diagnose(lambda c: c.copies > 1 and not c.in_turn)
    assert d.causes[0].axis == "copies"


def test_outage_during_confirmation_is_not_a_cause():
    runs = []

    def fails(cond):  # seed 0 fails once by accident; everything breaks later on
        runs.append(cond)
        return cond.hash_seed == 1 and runs.count(cond) == 1 or len(runs) > 24

    assert not Doctor(FakeRunner(fails), "t.py::victim", axes=["hash"]).diagnose().causes


def test_budget_stops_the_search():
    assert diagnose(lambda c: False, budget=-1).out_of_budget


# -- CI logs -----------------------------------------------------------------
STAMP = "2025-05-04T23:59:{:02d}.1234567Z "


def log_of(*lines):
    return "\n".join(STAMP.format(i) + line for i, line in enumerate(lines))


def test_parse_verbose_log():
    found = logs.parse_log("\ufeff" + log_of(
        "============ test session starts ============",
        "platform linux -- Python 3.11.4, pytest-8.0.0, pluggy-1.4.0",
        "Using --randomly-seed=1234",
        "tests/test_a.py::test_one \x1b[32mPASSED\x1b[0m    [ 33%]",
        "tests/test_a.py::test_two[a b] FAILED    [ 66%]",
        "tests/test_a.py::test_three PASSED    [100%]",
        "FAILED tests/test_a.py::test_two[a b] - assert 1 == 2",
    ))
    assert found == [{
        "test": "tests/test_a.py::test_two[a b]", "message": "assert 1 == 2",
        "error_type": "AssertionError", "failed_at": "2025-05-04T23:59:04+00:00",
        "platform": "linux", "python": "3.11.4", "randomly_seed": 1234,
        "ran_before": ["tests/test_a.py::test_one"], "traceback": None, "retried": False,
        "failed_together": 1}]


def test_parse_xdist_log_keeps_only_the_same_worker():
    found = logs.parse_log(log_of(
        "[gw0] [ 25%] PASSED t.py::a", "[gw1] [ 50%] PASSED t.py::b",
        "[gw1] [ 75%] FAILED t.py::c    [ 75%]", "FAILED t.py::c - pkg.errors.Boom: no"))
    assert found[0]["ran_before"] == ["t.py::b"]
    assert found[0]["error_type"] == "Boom"


def test_parse_log_keeps_the_right_traceback():
    found = {f["test"]: f["traceback"] for f in logs.parse_log(log_of(
        "=========== FAILURES ===========",
        "________ TestX.test_same[a b] ________", "", "    def test_same():", "tests/test_a.py:3: AssertionError",
        "________ TestX.test_same[a b] ________", "tests/test_b.py:9: ValueError",
        "_ ERROR at setup of test_z _", "boom",
        "====== short test summary info ======",
        "FAILED tests/test_b.py::TestX::test_same[a b] - ValueError",
        "FAILED tests/test_a.py::TestX::test_same[a b] - assert 0",
        "ERROR tests/test_a.py::test_z - RuntimeError: boom",
        "FAILED tests/test_a.py::test_gone - RuntimeError"))}
    assert found == {
        "tests/test_b.py::TestX::test_same[a b]": "tests/test_b.py:9: ValueError",
        "tests/test_a.py::TestX::test_same[a b]": "    def test_same():\ntests/test_a.py:3: AssertionError",
        "tests/test_a.py::test_z": "boom", "tests/test_a.py::test_gone": None}


def test_parse_log_without_a_summary():
    found = logs.parse_log(log_of(
        "=========== FAILURES ===========",
        "________ TestX.test_a[1.5] ________", "    def test_a():", ">       helper()",
        "tests/test_a.py:3: ", "_ _ _ _ _ _", "E       assert 1 == 2", "E        +  where 1 = f()",
        "src/pkg/util.py:9: AssertionError",
        "----- Captured stderr call -----", "E   not this",
        "________ Some other heading ________", "tests/test_a.py:3: ValueError",
        "=========== 1 failed in 0.1s ==========="))
    assert [(f["test"], f["message"], f["error_type"]) for f in found] == [
        ("tests/test_a.py::TestX::test_a[1.5]", "assert 1 == 2", "AssertionError")]
    assert found[0]["failed_at"] == "2025-05-04T23:59:01+00:00"


def test_parse_log_with_short_tracebacks_and_no_summary():
    found = logs.parse_log(log_of(
        "=========== FAILURES ===========",
        "________ TestX.test_a ________",
        "/w/.venv/lib/python3.12/site-packages/anyio/run.py:4: in run", "    return go()",
        "..\\tests\\helpers.py:8: in wrapper", "..\\tests\\test_a.py:97: in test_a", "    corpus.load()",
        "/w/.venv/lib/python3.12/site-packages/nltk/util.py:3: in load", "E   LookupError: no corpus",
        "________ test_only_library ________", "/usr/lib/python3/dist-packages/x.py:4: in y", "E   ValueError",
        "1 failed, 3 passed in 0.1s", "##[error]Process completed with exit code 1.", "later"))
    assert [(f["test"], f["traceback"].splitlines()[-1]) for f in found] == [
        ("../tests/test_a.py::TestX::test_a", "E   LookupError: no corpus")]


@pytest.mark.parametrize("line", ["2 failed, 3 passed in 1.02s", "##[error]Process completed", "FAILED t.py::a - E"])
def test_parse_log_ends_the_last_traceback(line):
    text = log_of("____ a ____", "t.py:3: ValueError", line, "Post job cleanup.", "FAILED t.py::a - ValueError")
    assert logs.parse_log(text)[0]["traceback"] == "t.py:3: ValueError"


def test_parse_log_names_windows_files_like_others():
    found = logs.parse_log(log_of("..\\tests\\t.py::a PASSED [ 50%]", "..\\tests\\t.py::b[c\\d] FAILED [100%]",
                                  "FAILED ..\\tests\\t.py::b[c\\d] - ValueError"))
    assert [(f["test"], f["ran_before"]) for f in found] == [("../tests/t.py::b[c\\d]", ["../tests/t.py::a"])]


def test_parse_log_with_short_tracebacks_and_a_bare_summary():
    found = logs.parse_log(log_of(
        "=== FAILURES ===", "____ test_a ____", "t.py:3: in test_a", "    go()", "E   KeyError: 'first'",
        "During handling of the above exception, another exception occurred:",
        "lib.py:9: in go", "E   pkg.Boom: no luck", "E", "E   more about it", "=== short test summary info ===", "FAILED t.py::test_a"))
    assert [(f["message"], f["error_type"]) for f in found] == [("pkg.Boom: no luck", "Boom")]


def test_parse_log_prefers_the_traceback_to_a_summary_without_a_type():
    found = logs.parse_log(log_of(
        "=== FAILURES ===", "____ test_a ____", ">   get()", "E   urllib.error.HTTPError: HTTP Error 503: busy", "", "u.py:6: HTTPError",
        "____ test_b ____", ">   assert f() == 2", "E   assert 1 == 2", "", "t.py:9: AssertionError",
        "=== short test summary info ===", "FAILED t.py::test_a - urllib.er...", "FAILED t.py::test_b - assert 1 == 2"))
    assert [(f["message"], f["error_type"]) for f in found] == [
        ("urllib.error.HTTPError: HTTP Error 503: busy", "HTTPError"), ("assert 1 == 2", "AssertionError")]


def test_parse_log_names_the_test_file_when_one_error_led_to_another():
    found = logs.parse_log(log_of(
        "=== FAILURES ===", "____ test_a ____", "lib/shell.py:7: in send", "    write()", "E   BrokenPipeError: gone", "",
        "The above exception was the direct cause of the following exception:", "",
        ">   run()", "", "tests/test_shell.py:3:", "_ _ _ _ _", ">   raise RuntimeError('dead')", "E   RuntimeError: dead", "",
        "lib/shell.py:9: RuntimeError", "1 failed in 1.0s"))
    assert [(f["test"], f["message"]) for f in found] == [("tests/test_shell.py::test_a", "RuntimeError: dead")]


def test_parse_log_names_crashes():
    found = logs.parse_log(log_of(
        "[gw0] [ 50%] PASSED tests\\t.py::a", "[gw0] [100%] FAILED tests\\t.py::b", "worker 'gw0' crashed while running 'tests\\\\t.py::b'",
        "FAILED tests\\t.py::b - wo..."))
    assert [(f["test"], f["error_type"], f["ran_before"]) for f in found] == [("tests/t.py::b", "Crash", ["tests/t.py::a"])]


@pytest.mark.parametrize("message, expected", [
    ("HTTPError: HTTP Error 503: Backend.max_conn reached", True), ("HTTPError: 429 Client Error: Too Many Requests", True),
    ("gaierror: [Errno 11001] getaddrinfo failed", True), ("HTTPClientError: HTTP 500: Internal Server Error", False),
    ("HTTPError: 503 Server Error: Service Unavailable for url: http://127.0.0.1:80/", False),
    ("AssertionError: assert 503 == 200", False), (None, False)])
def test_outside(message, expected):
    assert logs.outside(message) is expected


@pytest.mark.parametrize("ci_error, here, expected", [
    (("ValueError", "ValueError: took 1.25s at 0x7f12"), ("ValueError", "took 0.9s at 0xab"), "same"),
    (("AssertionError", "assert 1 == 2"), ("AssertionError", "assert 'left.txt' in listing"), "type"),
    (("AssertionError", "AssertionError: Mismatch in ro..."), ("AssertionError", "Mismatch in row 7"), "same"),
    (("pkg", None), ("pkg", "x"), "same"), (("KeyError", "KeyError: 1"), ("ValueError", "1"), "different"),
    (("AssertionError", "assert not {'C:/Users/a/b.txt'}"), ("AssertionError", "assert not {'C:\\\\Users\\\\x\\\\y.txt'}"), "same"),
    (("Crash", "worker died"), ("Timeout", "no result after 120s"), "same"), ((None, None), ("ValueError", "x"), None)])
def test_same_error(ci_error, here, expected):
    assert logs.same_error(*ci_error, *here) == expected


def test_parse_log_with_only_verbose_lines():
    found = logs.parse_log(log_of("[gw0] [ 25%] PASSED t.py::a", "[gw0] [ 50%] FAILED t.py::b",
                                  "=== FAILURES ===", "____ b ____", "E   ValueError: x", "t.py:3: ValueError"))
    assert [(f["test"], f["message"], f["ran_before"]) for f in found] == [("t.py::b", "ValueError: x", ["t.py::a"])]


def test_parse_log_when_a_plugin_prints_the_name_again():
    log = "\n".join((
        "[gw5] [ 50%] RERUN tests/t.py::T::test_a tests/t.py::T::test_a [SKIPPED] 0.15s",
        "[gw5] [ 50%] PASSED tests/t.py::T::test_a tests/t.py::T::test_a [PASSED] 0.25s",
        "[gw5] [100%] FAILED tests/t.py::test_b[x y] tests/t.py::test_b[x y] [FAILED] 0.29s"))
    found = {f["test"]: f for f in logs.parse_log(log)}
    assert {test: f["retried"] for test, f in found.items()} == {"tests/t.py::T::test_a": True, "tests/t.py::test_b[x y]": False}
    assert found["tests/t.py::test_b[x y]"]["ran_before"] == ["tests/t.py::T::test_a"]


def test_parse_log_with_inherited_tests():
    found = logs.parse_log(log_of(
        "[gw1] [ 10%] PASSED t.py::T::a <- common.py", "[gw1] [ 20%] RERUN t.py::T::b <- common.py t.py::T::b [SKIPPED] 0.2s",
        "[gw1] [ 30%] FAILED t.py::T::c <- common.py", "FAILED t.py::T::c - ValueError"))
    assert [(f["test"], f["ran_before"]) for f in found] == [("t.py::T::c", ["t.py::T::a"]), ("t.py::T::b", [])]
    found = logs.parse_log(log_of("t.py::T::a <- common.py PASSED [ 50%]", "t.py::T::c <- common.py FAILED [100%]"))
    assert [(f["test"], f["ran_before"]) for f in found] == [("t.py::T::c", ["t.py::T::a"])]


def test_parse_log_tells_retried_tests_apart():
    found = logs.parse_log(log_of(
        "t.py::a RERUN   [ 50%]", "t.py::a PASSED   [ 50%]", "t.py::b RERUN   [100%]", "t.py::b FAILED   [100%]",
        "RERUN t.py::a", "FAILED t.py::b - ValueError"))
    assert {f["test"]: (f["retried"], f["failed_together"]) for f in found} == {
        "t.py::a": (True, 1), "t.py::b": (False, 1)}


class FakeGitHub:
    """Answers the scanner's requests. Every run is (id, branch, attempts), oldest first; an attempt is
    a dict of job name -> log lines when it failed, or None when it passed."""

    def __init__(self, *runs, minutes=10, days_ago=2, changed=("t.py",)):
        self.runs, self.minutes, self.calls, self.changed = {str(r[0]): r for r in runs}, minutes, [], changed
        self.day = date.today() - timedelta(days=days_ago)

    def run(self, id, branch, attempts):
        return {"id": id, "workflow_id": 5, "head_sha": f"c{id}", "head_branch": branch,
                "run_attempt": len(attempts), "head_repository": {"full_name": "o/r"},
                "conclusion": "failure" if any(attempts[-1].values()) else "success",
                "created_at": f"{self.day}T{id:02}:00:00Z", "run_started_at": "2025-01-01T00:00:00Z",
                "updated_at": f"2025-01-01T00:{self.minutes:02}:00Z"}

    def __call__(self, path):
        self.calls.append(path)
        if "workflows?" in path:
            return json.dumps({"workflows": [
                {"id": 5, "state": "active", "path": ".github/workflows/test.yml"},
                {"id": 6, "state": "active", "path": "dynamic/codeql"}]})
        if "/git/trees/" in path:
            return json.dumps({"tree": [{"path": p} for p in ("docs", "lib/t.py", "lib/conftest.py", "u/conftest.py")]})
        if "/commits?" in path:
            changed = any(f"path=lib/{name}&" in path for name in self.changed)
            when = f"{date.today()}T00:00:00Z" if changed else "2020-01-01T00:00:00Z"
            return json.dumps([{"sha": "f" * 40, "commit": {"message": "Fix x\n\nbody", "committer": {"date": when}}}])
        if "/workflows/5/runs?" in path:
            runs = [r for r in (self.run(*r) for r in self.runs.values()) if f"status={r['conclusion']}" in path]
            if "created=" in path:
                first, last = path.split("created=")[1].split("..")
                runs = [r for r in runs if first <= r["created_at"] <= last]
            return json.dumps({"workflow_runs": runs})
        if path.endswith("/logs"):
            id, attempt, name = path.split("/")[-2].split("-")
            return log_of(*(self.runs[id][2][int(attempt)][name] or ()))
        id = path.split("/runs/")[1].split("/")[0]
        attempts = self.runs[id][2]
        n = int(path.split("/attempts/")[1].split("/")[0]) - 1 if "/attempts/" in path else len(attempts) - 1
        return json.dumps({"total_count": len(attempts[n]), "jobs": [
            {"id": f"{id}-{n}-{name}", "name": name, "html_url": "u", "conclusion": "failure" if log else "success"}
            for name, log in attempts[n].items()]})


def test_scan_ranks_mass_failures_last():
    mass = [f"FAILED t.py::mass{i} - OSError" for i in range(12)] + ["FAILED t.py::both - OSError"]
    github = FakeGitHub((1, "a", [{"test": mass}, {"test": None}]),
                        (2, "b", [{"test": ["FAILED t.py::both - ValueError: real"]}, {"test": None}]),
                        (3, "c", [{"test": ["FAILED t.py::alone - ValueError"]}, {"test": None}]))
    tests = ci.scan("o/r", fetch=github)["tests"]
    assert [t["test"] for t in tests[:2]] == ["t.py::both", "t.py::alone"]
    assert tests[0]["failures"][0]["message"] == "ValueError: real"  # the clearer of its two failures
    assert [t["crowd"] for t in tests] == [False, False] + [True] * 12


@pytest.mark.parametrize("message, expected", [
    ("SSLWantWriteError(3, 'x') [single exception in ExceptionGroup]", "SSLWantWriteError"),
    ("pkg.Boom", "Boom"), ("AssertionErr...", None), ("no idea what", None), (None, None),
    ("worker 'gw1' crashed while running 't.py::a'", "Crash"),
    ("Failed: Timeout (>60.0s) from pytest-timeout.", "Timeout")])
def test_error_type(message, expected):
    assert logs.error_type(message) == expected


def test_case_matches_installed_copy(tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"tests": [
        {"test": "../lib/trio/test_ssl.py::test_x", "failures": [{"message": "m"}]}]}))
    assert cli._pick_case(cases, "src/trio/test_ssl.py::test_x")[0] == "src/trio/test_ssl.py::test_x"
    with pytest.raises(ShakedownError):
        cli._pick_case(cases, "test_other.py::test_y")
    fixed, open_ = ({"test": f"t.py::{name}", "failures": [{}], "changed_since": change}
                    for name, change in (("a", {"commit": "c"}), ("b", None)))
    cases.write_text(json.dumps({"tests": [fixed, open_]}))
    assert cli._pick_case(cases, None)[0] == "t.py::b"
    cases.write_text('{"tests": []}')
    with pytest.raises(ShakedownError, match="lists no tests"):
        cli._pick_case(cases, None)


def test_parse_ignores_other_failures():
    assert logs.parse_log(log_of("FAILED to connect", "npm ERR! FAILED", "make: *** Error 1")) == []


X, Y = ["FAILED t.py::x - ValueError: bad"], ["FAILED t.py::y - KeyError"]


def test_scan_reads_only_jobs_that_were_fixed_by_a_rerun():
    github = FakeGitHub((1, "a", [{"test": X, "lint": None}, {"test": None, "lint": None}]),
                        (2, "a", [{"test": None}]),
                        (3, "a", [{"test": X, "docs": Y}, {"test": None, "docs": Y}]))
    tests = ci.scan("o/r", fetch=github)["tests"]
    assert [(t["test"], t["count"], t["evidence"]) for t in tests] == [("t.py::x", 2, ci.RERUN)]
    assert tests[0]["last_failed"] == str(github.day)
    assert tests[0]["changed_since"] == {"commit": "f" * 9, "title": "Fix x", "file": "lib/t.py"}
    read = [c for c in github.calls if c.endswith("/logs")]
    assert not any("1-0-lint" in c or "/jobs/2-" in c or "3-0-docs" in c for c in read)


def test_scan_compares_branches():
    ok = {"test": None}
    github = FakeGitHub((1, "a", [{"test": X}]), (2, "a", [{"test": X + Y}]), (3, "b", [ok]), (4, "c", [{"test": X}]))
    tests = ci.scan("o/r", fetch=github)["tests"]
    assert [(t["test"], t["branches"], t["evidence"]) for t in tests] == [("t.py::x", 2, ci.BRANCHES)]
    # Nothing passed in between: the main branch may simply have been broken.
    github = FakeGitHub((1, "z", [ok]), (2, "a", [{"test": X}]), (3, "b", [{"test": X}]), (4, "c", [ok]))
    assert ci.scan("o/r", fetch=github)["tests"] == []


def test_scan_wants_the_same_error_on_the_other_branch():
    style = [[{"test": [f"FAILED t.py::style - AssertionError: {why}"]}] for why in ("too long: a.py", "unused import os")]
    github = FakeGitHub((1, "a", style[0]), (2, "b", [{"test": None}]), (3, "c", style[1]))
    assert ci.scan("o/r", fetch=github)["tests"] == []


def test_scan_ignores_tests_that_were_broken_for_a_while():
    ok, bad = [{"test": None}], [{"test": X}]
    # Only the branch with the fix passes. The first failure was the change that announced the trouble.
    broken = FakeGitHub((1, "a", bad), (2, "b", ok), (3, "c", bad), (4, "d", bad), (5, "fix", ok),
                        (6, "e", bad), (7, "f", bad), (8, "g", bad), (9, "h", ok))
    assert ci.scan("o/r", fetch=broken)["tests"] == []
    # It came and went once, and then stayed broken.
    broken = FakeGitHub((1, "a", bad), (2, "b", ok), (3, "c", bad), (4, "d", bad), (5, "e", ok))
    assert ci.scan("o/r", fetch=broken)["tests"] == []
    # Here two failures follow each other by chance.
    flaky = FakeGitHub((1, "a", bad), (2, "b", ok), (3, "c", bad), (4, "d", bad), (5, "e", ok), (6, "f", bad))
    assert [t["test"] for t in ci.scan("o/r", fetch=flaky)["tests"]] == ["t.py::x"]


def test_scan_sees_a_job_pass_in_a_run_that_failed():
    mixed = [{"test": None, "docs": ["make: *** Error 1"]}]
    github = FakeGitHub((1, "a", [{"test": X}]), (2, "b", mixed), (3, "c", [{"test": X}]), (4, "d", [{"test": None}]))
    assert [t["test"] for t in ci.scan("o/r", fetch=github)["tests"]] == ["t.py::x"]


def test_scan_ignores_optional_jobs_that_always_fail():
    class Optional(FakeGitHub):
        def run(self, id, branch, attempts):
            return {**super().run(id, branch, attempts), "conclusion": "success" if id == 2 else "failure"}

    github = Optional((1, "a", [{"test": None, "nightly": X}]), (2, "b", [{"test": None, "nightly": X}]),
                      (3, "c", [{"test": None, "nightly": X}]))
    assert ci.scan("o/r", fetch=github)["tests"] == []


@pytest.mark.parametrize("changed, expected", [(["conftest.py"], "lib/conftest.py"), ([], None)])
def test_scan_notices_a_fix_in_conftest(changed, expected):
    github = FakeGitHub((1, "a", [{"test": X}, {"test": None}]), changed=changed)
    change = ci.scan("o/r", fetch=github)["tests"][0]["changed_since"]
    assert (change and change["file"]) == expected
    assert not any("path=u/" in c for c in github.calls)


def test_scan_asks_every_question_once():
    many = [f"FAILED t.py::x{i} - ValueError" for i in range(9)]
    github = FakeGitHub((1, "a", [{"test": many}]), (2, "b", [{"test": None}]), (3, "c", [{"test": many}]))
    assert len(ci.scan("o/r", fetch=github)["tests"]) == 9
    assert max(github.calls.count(c) for c in github.calls if "path=" in c or "created=" in c) == 1


def test_scan_checks_the_first_tests_of_each_kind_for_a_fix():
    runs = [(i, f"b{i}", [{"test": [f"FAILED t.py::p{i}{j} - ValueError" for j in range(9)]}, {"test": None}])
            for i in range(1, 7)]
    github = FakeGitHub((7, "x", [{"test": X}]), *runs, (8, "y", [{"test": None}]), (9, "z", [{"test": X}]))
    tests = ci.scan("o/r", fetch=github)["tests"]
    checked = [t["evidence"] for t in tests if t["changed_since"]]
    assert len(tests) == 55 and checked == [ci.RERUN] * ci.SHOWN + [ci.BRANCHES]


def test_scan_stops_at_the_request_limit():
    def fetch(path, github=FakeGitHub((1, "a", [{"test": X}, {"test": None}]))):
        if path.endswith("/logs"):
            raise ci.LimitReached("limit")
        return github(path)

    with pytest.raises(ci.LimitReached):
        ci.scan("o/r", fetch=fetch)


def test_scan_ignores_runs_where_many_jobs_failed():
    broken = {f"test{i}": X for i in range(4)}
    github = FakeGitHub((1, "a", [broken]), (2, "b", [{"test": None}]), (3, "c", [broken]))
    assert ci.scan("o/r", fetch=github)["tests"] == []


def test_scan_finds_tests_that_pytest_retried():
    class Retrying(FakeGitHub):
        def __call__(self, path):
            if path.endswith("/logs") and "/jobs/2-" in path:
                return log_of("plugins: rerunfailures-15.0", "t.py::z RERUN [ 50%]", "t.py::z PASSED [ 50%]")
            return super().__call__(path)

    github = Retrying((1, "a", [{"test 3.12": ["plugins: xdist-3, rerunfailures-15.0", *X]}]),
                      (2, "b", [{"test 3.13": None}]))
    tests = ci.scan("o/r", fetch=github)["tests"]
    assert [(t["test"], t["evidence"]) for t in tests] == [("t.py::z", ci.RETRY)]


@pytest.mark.parametrize("case", [{"minutes": 1}, {"days_ago": 95}])
def test_scan_skips_quick_workflows_and_deleted_logs(case):
    github = FakeGitHub((1, "a", [{"test": X}, {"test": None}]), **case)
    assert ci.scan("o/r", fetch=github)["runs"] == 0


def test_scan_spends_its_limit_on_test_logs():
    lint = [(i, f"b{i}", [{f"lint{'abcdef'[i]}": ["nothing"]}, {f"lint{'abcdef'[i]}": None}]) for i in range(1, 4)]
    github = FakeGitHub((0, "a", [{"test": X}, {"test": None}]), *lint)
    assert [t["test"] for t in ci.scan("o/r", max_jobs=2, fetch=github)["tests"]] == ["t.py::x"]


def test_scan_ranks_outside_trouble_after_real_failures():
    down = [f"FAILED t.py::web - HTTPError: HTTP Error 503: busy"]
    github = FakeGitHub(*((i, "a", [{"test": down}, {"test": None}]) for i in (1, 2)), (3, "b", [{"test": X}, {"test": None}]))
    assert [(t["test"], t["outside"]) for t in ci.scan("o/r", fetch=github)["tests"]] == [("t.py::x", False), ("t.py::web", True)]


class FakePull(FakeGitHub):
    """The newest run belongs to pull request 7. Runs of the branch 'main' are what it is compared with."""

    def __call__(self, path):
        me = list(self.runs)[-1]
        if path.endswith("/pulls/7"):
            return json.dumps({"head": {"sha": f"c{me}"}, "base": {"ref": "main"}})
        if "/pulls/7/files" in path:
            return json.dumps([{"filename": "lib/t.py"}])
        if "/actions/runs?head_sha=" in path:
            return json.dumps({"workflow_runs": [{**self.run(*self.runs[me]), "status": "completed"}]})
        if "/workflows/5/runs?created=" in path:
            self.calls.append(path)
            runs = [self.run(*r) for r in reversed(self.runs.values())]
            if "&branch=main&" in path:
                return json.dumps({"workflow_runs": [r for r in runs if r["head_branch"] == "main"]})
            return json.dumps({"workflow_runs": [r for r in runs if r["conclusion"] == "failure"]})
        return super().__call__(path)


def verdicts(*runs):
    github = FakePull(*runs)
    result = check.check("o/r#7", fetch=github)
    text = report.pull_request(result)
    return {t["test"]: t["verdict"] for j in result["jobs"] for t in j["tests"]}, text, github


def test_check_sorts_failures_by_where_else_they_happen():
    down = ["FAILED u.py::web - HTTPError: HTTP Error 503: busy"]
    mine = ["FAILED t.py::new - KeyError: 1"]
    found, text, _ = verdicts((1, "main", [{"test": X}]), (2, "other", [{"test": Y}]), (3, "main", [{"test": None}]),
                              (4, "me", [{"test": X + Y + down + mine}]))
    assert found == {"t.py::x": check.BASE, "t.py::y": check.OTHERS, "u.py::web": check.OUTSIDE, "t.py::new": check.ONLY_HERE}
    assert text.index("t.py::new") < text.index("u.py::web") < text.index("t.py::y") < text.index("t.py::x")
    assert "failed in 1 of 2 runs on main" in text and "changes that test file" in text


def test_check_wants_the_same_error():
    found, _, _ = verdicts((1, "main", [{"test": ["FAILED t.py::x - KeyError: 1"]}]),
                           (2, "other", [{"test": ["FAILED t.py::x - ValueError: something else entirely"]}]), (3, "me", [{"test": X}]))
    assert found == {"t.py::x": check.ONLY_HERE}


def test_check_does_not_read_other_branches_without_need():
    _, _, github = verdicts((1, "main", [{"test": X}]), (2, "other", [{"test": Y}]), (3, "me", [{"test": X}]))
    assert not any("/jobs/2-" in c for c in github.calls)


def test_check_compares_whole_jobs_without_test_results():
    broken = ["make: *** Error 1"]
    result = check.check("https://github.com/o/r/pull/7/files", fetch=FakePull(
        (1, "main", [{"docs": broken, "lint": None}]), (2, "other", [{"lint": broken}]),
        (3, "me", [{"docs": broken, "lint": broken}])))
    # Other people's lint failures say nothing about this one.
    assert {j["job"]: j["verdict"] for j in result["jobs"]} == {"docs": check.BASE, "lint": check.UNKNOWN}
    assert "JOBS WITHOUT TEST RESULTS" in report.pull_request(result)


def test_check_of_a_green_pull_request(monkeypatch, capsys):
    github = FakePull((1, "main", [{"test": None}]), (2, "me", [{"test": None}]))
    monkeypatch.setattr(check, "check", lambda pull, log, real=check.check: real(pull, fetch=github, log=log))
    assert cli.main(["check", "o/r#7"]) == 0
    assert "No failed GitHub Actions jobs" in capsys.readouterr().out
    assert cli.main(["check", "o/r"]) == 2


def test_stuck_request_is_tried_again(monkeypatch):
    limits = []

    def run(command, timeout, **_):
        limits.append(timeout)
        if len(limits) == 1:
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, 0, b"answer", b"")

    monkeypatch.setattr(ci.subprocess, "run", run)
    assert ci._gh("repos/o/r/commits") == "answer" and len(limits) == 2
    limits.clear()
    with pytest.raises(ShakedownError, match="did not finish"):
        ci._gh("repos/o/r/actions/jobs/1/logs")


def test_scan_rejects_bad_repo_name():
    with pytest.raises(ShakedownError):
        ci.scan("not a repo", fetch=None)


# -- output ------------------------------------------------------------------
def test_html_escapes_test_output():
    d = diagnose(lambda c: c.hash_seed == 1)
    d.nodeid = "t.py::x[<script>alert(1)</script>]"
    assert "<script>" not in report.html(d)
    assert "--hash-seed 1" in report.text(d)
    json.dumps(d.to_dict())


def test_repro_command_parses_back_to_the_same_condition():
    cond = Condition(3, 4, "2025-01-01", "UTC0", "2", 0.5, 0.6, ("a.py:F.g", "b.py:h"), 0.4, 4, True, 8,
                     ("t.py::a", "t.py::b"))
    args = cli.build_parser().parse_args(["run", "t.py::x", *cond.flags()])
    assert (args.hash_seed, args.rng_seed, args.clock, args.tz) == (3, 4, "2025-01-01", "UTC0")
    assert (args.network, args.thread_delay, args.io_delay, args.copies, args.in_turn, args.load) == (
        "2", 0.5, 0.6, 4, True, 8)
    assert (tuple(args.after), tuple(args.pause_at), args.pause) == (cond.after, cond.pause_at, 0.4)


def test_explain_talks_to_ollama():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = json.dumps({"response": body["model"] + " ok "}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    d = diagnose(lambda c: c.hash_seed == 1)
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        assert explain.ask_ollama(explain._prompt(d), "m", url) == "m ok"
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(ShakedownError, match="Ollama"):
        explain.ask_ollama("p", "m", url)


FAKE_CODEX = """
import pathlib, sys
args = sys.argv[1:]
if args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr); sys.exit(MODE == "out")
assert args[0] == "exec" and args[-1] == "-" and "read-only" in args
prompt = sys.stdin.read()
if MODE == "limit":
    print("ERROR: You've hit your usage limit.", file=sys.stderr); sys.exit(1)
pathlib.Path(args[args.index("--output-last-message") + 1]).write_text("Hash order. " + str("Test: t.py" in prompt))
"""


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    def install(mode):
        script = tmp_path / "fake.py"
        script.write_text(f"MODE = {mode!r}\n" + FAKE_CODEX, encoding="utf-8")
        if os.name == "nt":
            exe = tmp_path / "codex.cmd"
            exe.write_text(f'@"{sys.executable}" "{script}" %*\n')
        else:
            exe = tmp_path / "codex"
            exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
            exe.chmod(0o755)
        monkeypatch.setattr(explain.shutil, "which", lambda name: str(exe))
    return install


def test_chatgpt_explains(fake_codex):
    fake_codex("ok")
    d = diagnose(lambda c: c.hash_seed == 1)
    assert explain.explain(d, "chatgpt") == "Hash order. True"
    assert explain.explain(d, "chatgpt:some-model") == "Hash order. True"


@pytest.mark.parametrize("mode, message", [("out", "shakedown login"), ("limit", "usage limit")])
def test_chatgpt_problems_are_reported(fake_codex, mode, message):
    fake_codex(mode)
    with pytest.raises(ShakedownError, match=message):
        explain.ask_chatgpt("hello")


def test_chatgpt_without_codex(monkeypatch):
    monkeypatch.setattr(explain.shutil, "which", lambda name: None)
    with pytest.raises(ShakedownError, match="npm install"):
        explain.chatgpt_status()


@pytest.mark.parametrize("engine, model", [("llama3", "llama3"), ("ollama:qwen3:8b", "qwen3:8b")])
def test_ollama_model_names(monkeypatch, engine, model):
    monkeypatch.setattr(explain, "ask_ollama", lambda prompt, m: m)
    assert explain.explain(diagnose(lambda c: c.hash_seed == 1), engine) == model


def test_markdown_gives_an_ordinary_command_where_it_can():
    case = {"url": "https://ci/1", "error_type": "AssertionError"}
    text = report.markdown(diagnose(lambda c: c.hash_seed == 1, ci=case))
    assert "PYTHONHASHSEED=1 pytest t.py::victim" in text and "10 of 10" in text and "https://ci/1" in text
    order = report.markdown(diagnose(lambda c: "t.py::a b" in c.after, suite=["t.py::a b", "t.py::victim"]))
    assert "pytest 't.py::a b' t.py::victim" in order
    seed = report.markdown(diagnose(lambda c: c.rng_seed == 1))
    assert "shakedown run t.py::victim --rng-seed 1" in seed
    with pytest.raises(ShakedownError):
        report.markdown(diagnose(lambda c: False))
