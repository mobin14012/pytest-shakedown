import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shakedown import ci, cli, explain, report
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
    found = ci.parse_log("\ufeff" + log_of(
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
        "ran_before": ["tests/test_a.py::test_one"], "traceback": None, "failed_together": 1}]


def test_parse_xdist_log_keeps_only_the_same_worker():
    found = ci.parse_log(log_of(
        "[gw0] [ 25%] PASSED t.py::a", "[gw1] [ 50%] PASSED t.py::b",
        "[gw1] [ 75%] FAILED t.py::c", "FAILED t.py::c - pkg.errors.Boom: no"))
    assert found[0]["ran_before"] == ["t.py::b"]
    assert found[0]["error_type"] == "Boom"


def test_parse_log_keeps_the_right_traceback():
    found = {f["test"]: f["traceback"] for f in ci.parse_log(log_of(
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


def test_scan_ranks_mass_failures_last():
    logs = {"1": [f"FAILED t.py::mass{i} - OSError" for i in range(12)] + ["FAILED t.py::both - OSError"],
            "2": ["FAILED t.py::both - ValueError: real"], "3": ["FAILED t.py::alone - ValueError"]}

    def fetch(path):
        if "runs?" in path:
            return json.dumps({"workflow_runs": [
                {"id": i, "run_attempt": 2, "head_sha": f"c{i}"} for i in logs]})
        if path.endswith("/logs"):
            return log_of(*logs[path.split("/")[-2]])
        run = path.split("/runs/")[1].split("/")[0]
        return json.dumps({"jobs": [{"id": run, "name": "tests", "conclusion": "failure", "html_url": "u"}]})

    tests = ci.scan("o/r", fetch=fetch)["tests"]
    assert [t["test"] for t in tests[:2]] == ["t.py::both", "t.py::alone"]
    assert tests[0]["failures"][0]["message"] == "ValueError: real"  # the clearer of its two failures
    assert [t["crowd"] for t in tests] == [False, False] + [True] * 12


@pytest.mark.parametrize("message, expected", [
    ("SSLWantWriteError(3, 'x') [single exception in ExceptionGroup]", "SSLWantWriteError"),
    ("pkg.Boom", "Boom"), ("AssertionErr...", None), ("no idea what", None), (None, None)])
def test_error_type(message, expected):
    assert ci.error_type(message) == expected


def test_case_matches_installed_copy(tmp_path):
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"tests": [
        {"test": "../lib/trio/test_ssl.py::test_x", "failures": [{"message": "m"}]}]}))
    assert cli._pick_case(cases, "src/trio/test_ssl.py::test_x")[0] == "src/trio/test_ssl.py::test_x"
    with pytest.raises(ShakedownError):
        cli._pick_case(cases, "test_other.py::test_y")
    cases.write_text('{"tests": []}')
    with pytest.raises(ShakedownError, match="lists no tests"):
        cli._pick_case(cases, None)


def test_parse_ignores_other_failures():
    assert ci.parse_log(log_of("FAILED to connect", "npm ERR! FAILED", "make: *** Error 1")) == []


def test_scan_reads_only_failed_attempts():
    calls = []

    def fetch(path):
        calls.append(path)
        if "runs?" in path:
            return json.dumps({"workflow_runs": [
                {"id": 1, "run_attempt": 2, "head_sha": "abc"},
                {"id": 2, "run_attempt": 1, "head_sha": "def"}]})
        if path.endswith("/logs"):
            return log_of("FAILED t.py::x - ValueError: bad")
        return json.dumps({"jobs": [
            {"id": 7, "name": "tests", "conclusion": "failure", "html_url": "u"},
            {"id": 8, "name": "lint", "conclusion": "success", "html_url": "v"}]})

    result = ci.scan("o/r", fetch=fetch)
    assert [t["test"] for t in result["tests"]] == ["t.py::x"]
    assert not any("/jobs/8/" in c or "/runs/2/" in c for c in calls)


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
    cond = Condition(3, 4, "2025-01-01", "UTC0", "2", 0.5, ("a.py:F.g", "b.py:h"), 0.4, 4, True, 8,
                     ("t.py::a", "t.py::b"))
    args = cli.build_parser().parse_args(["run", "t.py::x", *cond.flags()])
    assert (args.hash_seed, args.rng_seed, args.clock, args.tz) == (3, 4, "2025-01-01", "UTC0")
    assert (args.network, args.thread_delay, args.copies, args.in_turn, args.load) == (
        "2", 0.5, 4, True, 8)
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
