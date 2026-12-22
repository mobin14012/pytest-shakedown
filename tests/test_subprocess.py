"""These start real pytest subprocesses."""
import pytest

from shakedown.runner import Condition, Runner, ShakedownError

SUITE = '''
import datetime, os, random, socket, threading, time
import pytest

STATE = []

def test_pollute(): STATE.append(1)
def test_clean(): assert not STATE
def test_seed(): assert random.random() == pytest.approx(0.8444218515250481)
def test_year(): assert datetime.date.today().year == 1999
def test_zone(): assert datetime.datetime(2025, 1, 1, tzinfo=datetime.timezone.utc).astimezone().hour == 13
def test_hash(): assert os.environ["PYTHONHASHSEED"] == "5"
def test_offline(): socket.create_connection(("example.com", 80), timeout=5)
def test_loopback():
    with socket.create_server(("127.0.0.1", 0)) as s:
        socket.create_connection(s.getsockname()).close()
def test_thread():
    done = threading.Event()
    threading.Thread(target=done.set).start()
    assert done.wait(0.1)
def test_hang(): time.sleep(60)
def test_exit(): os._exit(3)
@pytest.mark.skip
def test_skipped(): pass
'''


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    folder = tmp_path_factory.mktemp("my project")  # a space, on purpose
    (folder / "test_it.py").write_text(SUITE)
    return Runner(folder)


@pytest.mark.parametrize("test, condition, failed", [
    ("clean", Condition(), False),
    ("clean", Condition(after=("test_it.py::test_pollute",)), True),
    ("seed", Condition(rng_seed=0), False),
    ("year", Condition(clock="1999-05-05T10:00:00"), False),
    ("year", Condition(), True),
    ("zone", Condition(tz="BBB-13"), False),
    ("zone", Condition(tz="UTC0"), True),
    ("hash", Condition(hash_seed=5), False),
    ("offline", Condition(network="block"), True),
    ("loopback", Condition(network="block"), False),
    ("thread", Condition(thread_delay=0.4), True),
    ("thread", Condition(), False),
    ("clean", Condition(copies=3), False),
])
def test_condition_reaches_the_test(runner, test, condition, failed):
    assert runner.run(f"test_it.py::test_{test}", condition).failed is failed


def test_hang_and_crash_count_as_failures(runner):
    runner.timeout = 5
    try:
        assert runner.run("test_it.py::test_hang").type == "Timeout"
    finally:
        runner.timeout = 120
    assert runner.run("test_it.py::test_exit").type == "Crash"


@pytest.mark.parametrize("test", ["test_it.py::test_skipped", "test_it.py::test_nope", "missing.py::test_x"])
def test_undiagnosable_tests_are_an_error(runner, test):
    with pytest.raises(ShakedownError):
        runner.run(test)


def test_ci_failure_is_replayed_end_to_end(tmp_path, capsys):
    """Log -> case -> diagnosis. The bug shows only on 1 March, which no built-in clock tries."""
    import json

    from shakedown import ci, cli

    (tmp_path / "test_bill.py").write_text(
        "import datetime\n"
        "def test_first(): pass\n"
        "def test_due():\n"
        "    today = datetime.date.today()\n"
        "    if (today.month, today.day) == (3, 1): raise ValueError('no invoice day')\n")
    log = "\n".join([
        "2025-03-01T04:00:00.0Z test_bill.py::test_first PASSED [ 50%]",
        "2025-03-01T04:00:01.0Z test_bill.py::test_due FAILED [100%]",
        "2025-03-01T04:00:02.0Z FAILED test_bill.py::test_due - ValueError: no invoice day"])
    failures = ci.parse_log(log)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"tests": [{"test": failures[0]["test"], "failures": failures}]}))
    out = tmp_path / "out.json"
    code = cli.main(["diagnose", "--cases", str(cases), "--project", str(tmp_path), "--axes", "clock",
                     "--confirm", "5", "--json", str(out), "--html", str(tmp_path / "r.html")])
    cause = json.loads(out.read_text())["causes"][0]
    assert code == 0
    assert cause["failing"]["condition"]["clock"] == "2025-03-01T04:00:01+00:00"
    assert cause["matches_ci"] is True
    assert "Same error type as the CI failure" in capsys.readouterr().out
