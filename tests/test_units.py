import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shakedown import ci, cli, explain, report
from shakedown.engine import Doctor, ddmin
from shakedown.runner import Condition, Outcome, ShakedownError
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


def test_two_polluters_are_both_named():
    suite = [f"t.py::t{i}" for i in range(12)] + ["t.py::victim"]
    d = diagnose(lambda c: {"t.py::t2", "t.py::t9"} <= set(c.after), suite=suite)
    assert d.causes[0].axis == "order"
    assert set(d.causes[0].failing.condition.after) == {"t.py::t2", "t.py::t9"}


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
        "ran_before": ["tests/test_a.py::test_one"]}]


def test_parse_xdist_log_keeps_only_the_same_worker():
    found = ci.parse_log(log_of(
        "[gw0] [ 25%] PASSED t.py::a", "[gw1] [ 50%] PASSED t.py::b",
        "[gw1] [ 75%] FAILED t.py::c", "FAILED t.py::c - pkg.errors.Boom: no"))
    assert found[0]["ran_before"] == ["t.py::b"]
    assert found[0]["error_type"] == "Boom"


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
    cond = Condition(3, 4, "2025-01-01", "UTC0", "2", 0.5, 4, 8, ("t.py::a", "t.py::b"))
    args = cli.build_parser().parse_args(["run", "t.py::x", *cond.flags()])
    assert (args.hash_seed, args.rng_seed, args.clock, args.tz) == (3, 4, "2025-01-01", "UTC0")
    assert (args.network, args.thread_delay, args.copies, args.load) == ("2", 0.5, 4, 8)
    assert tuple(args.after) == cond.after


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
    try:
        assert explain.explain(d, "m", f"http://127.0.0.1:{server.server_port}") == "m ok"
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(ShakedownError, match="Ollama"):
        explain.explain(d, "m", f"http://127.0.0.1:{server.server_port}")
