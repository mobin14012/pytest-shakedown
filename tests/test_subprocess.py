"""These start real pytest subprocesses."""
import socket

import pytest

from shakedown.runner import Condition, Runner, ShakedownError, NotReached

SUITE = '''
import asyncio, datetime, os, random, secrets, socket, subprocess, sys, threading, time, unittest, uuid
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
async def echo(reader, writer):
    while data := await reader.read(9):
        writer.write(data)
    writer.close()
async def answer(patient):
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
    got = []
    async def listen():
        got.append(await reader.read(9))
    listening = asyncio.create_task(listen())
    writer.write(b"hi")
    if patient: await asyncio.wait_for(listening, 20)
    else: await asyncio.sleep(0.15)
    writer.close(); server.close()
    return got
def test_reply_by_then(): assert asyncio.run(answer(patient=False)) == [b"hi"]
def test_reply_awaited(): assert asyncio.run(answer(patient=True)) == [b"hi"]
def test_many_replies():
    async def talk():
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
        for i in range(200):
            writer.write(b"%03d" % i)
            assert await reader.readexactly(3) == b"%03d" % i
        writer.close(); server.close()
        for _ in range(3):
            assert await asyncio.to_thread(len, "abc") == 3
        await asyncio.wait_for(asyncio.sleep(0.01), 5)
    asyncio.run(talk())
def test_child_process():
    out = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, input=b"", timeout=30)
    assert out.stdout.strip() == b"1"
def test_uuid(): assert uuid.uuid4().bytes[0] > 8
def test_secret(): assert secrets.randbelow(100) > 3
def test_own_generator(): assert random.Random().random() > 0.03
KEPT = []
def test_kept_generator():
    if not KEPT: KEPT.append(random.Random())
    assert KEPT[0].random() > 0.03
def test_generators_differ(): assert random.Random().random() != random.Random().random()
class TestCase(unittest.TestCase):
    def setUp(self): self.value = random.random()
    def test_rare(self): self.assertGreater(self.value, 0.03)
@pytest.fixture
def value(): return random.random()
def test_fixture(value): assert value > 0.03
def test_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", FREE_PORT)); s.listen(); time.sleep(1.5)
def test_hang(): time.sleep(60)
def test_exit(): os._exit(3)
@pytest.mark.skip
def test_skipped(): pass
'''


@pytest.fixture(scope="module")
def runner(tmp_path_factory):
    folder = tmp_path_factory.mktemp("my project")  # a space, on purpose
    # Not a fixed number: then two runs of this suite at the same time would disturb each other.
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (folder / "test_it.py").write_text(SUITE.replace("FREE_PORT", str(port)))
    return Runner(folder)


@pytest.mark.parametrize("test, condition, failed", [
    ("clean", Condition(), False),
    ("clean", Condition(after=("test_it.py::test_pollute",)), True),
    ("seed", Condition(rng_seed=0), False),
    ("generators_differ", Condition(rng_seed=7), False),
    ("year", Condition(clock="1999-05-05T10:00:00"), False),
    ("year", Condition(), True),
    ("zone", Condition(tz="BBB-13"), False),
    ("zone", Condition(tz="UTC0"), True),
    ("hash", Condition(hash_seed=5), False),
    ("offline", Condition(network="block"), True),
    ("loopback", Condition(network="block"), False),
    ("thread", Condition(thread_delay=0.4), True),
    ("reply_by_then", Condition(), False),
    ("reply_by_then", Condition(io_delay=0.3), True),
    ("reply_awaited", Condition(io_delay=0.3), False),
    ("many_replies", Condition(io_delay=0.1), False),
    ("child_process", Condition(io_delay=0.3), False),
    ("thread", Condition(), False),
    ("clean", Condition(copies=3), False),
    ("port", Condition(copies=3), True),
    ("port", Condition(copies=3, in_turn=True), False),
])
def test_condition_reaches_the_test(runner, test, condition, failed):
    assert runner.run(f"test_it.py::test_{test}", condition).failed is failed


@pytest.mark.parametrize("test", ["uuid", "secret", "own_generator", "kept_generator", "TestCase::test_rare", "fixture"])
def test_swept_seed_fails_again_in_a_fresh_process(runner, test):
    nodeid = "test_it.py::" + (test if "::" in test else f"test_{test}")
    results = runner.sweep_seeds(nodeid, 0, 500)
    failing = next(s for s, failed in results.items() if failed)
    passing = next(s for s, failed in results.items() if not failed)
    assert runner.run(nodeid, Condition(rng_seed=failing)).failed
    assert not runner.run(nodeid, Condition(rng_seed=passing)).failed


RACY = """
import threading

class Box:
    '''Forgets a signal that comes before anyone waits.'''
    def __init__(self): self.cond = threading.Condition()
    def wait(self):
        with self.cond: return self.cond.wait(0.6)
    def signal(self):
        with self.cond: self.cond.notify_all()

def handshake(box, results):
    prepare()
    results.append(box.wait())

def prepare(): pass
"""
RACY_TEST = """
import threading, time
from app.box import Box, handshake

def test_race():
    box, results = Box(), []
    thread = threading.Thread(target=handshake, args=(box, results))
    thread.start(); time.sleep(0.1); box.signal(); thread.join()
    assert results == [True]
"""


@pytest.mark.parametrize("installed", [False, True])
def test_pause_finds_the_place_of_a_race(tmp_path, monkeypatch, installed):
    import os
    from shakedown.engine import Doctor

    source = tmp_path / "project" / "app"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("")
    (source / "box.py").write_text(RACY)
    tests = tmp_path / "project" / "tests"
    tests.mkdir()
    (tests / "test_race.py").write_text(RACY_TEST)
    path = tmp_path / "project"
    if installed:  # the tests use a copy in site-packages, as in many CI jobs
        path = tmp_path / "env" / "site-packages"
        path.mkdir(parents=True)
        source.rename(path / "app")
        original = tmp_path / "project" / "src" / "app"
        original.mkdir(parents=True)
        (original / "__init__.py").write_text("")
    monkeypatch.setenv("PYTHONPATH", str(path))
    d = Doctor(Runner(tmp_path / "project"), "tests/test_race.py::test_race", axes=["pauses"], confirm=5).diagnose()
    (point,) = d.causes[0].failing.condition.pause_at
    assert point.startswith("app/box.py:")
    assert point.split(":")[1].split(".")[-1] in ("handshake", "prepare", "wait")


def test_slow_neighbour_is_not_a_failure(runner):
    runner.timeout = 5
    try:
        with pytest.raises(NotReached):
            runner.run("test_it.py::test_clean", Condition(after=("test_it.py::test_hang",)))
    finally:
        runner.timeout = 120


def test_config_inside_the_tests_folder(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "pytest.ini").write_text("[pytest]")
    (tmp_path / "tests" / "test_x.py").write_text("def test_x(): pass")
    runner = Runner(tmp_path)
    assert runner.collect(["tests/test_x.py"]) == ["tests/test_x.py::test_x"]
    assert not runner.run("tests/test_x.py::test_x").failed


def test_pytest_that_cannot_start_is_an_error(tmp_path):
    (tmp_path / "test_x.py").write_text("def test_x(): pass")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --no-such-option")
    with pytest.raises(NotReached, match="no-such-option"):
        Runner(tmp_path).run("test_x.py::test_x")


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

    from shakedown import cli, logs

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
    failures = logs.parse_log(log)
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps({"tests": [{"test": failures[0]["test"], "failures": failures}]}))
    out = tmp_path / "out.json"
    code = cli.main(["diagnose", "--cases", str(cases), "--project", str(tmp_path), "--axes", "clock",
                     "--confirm", "5", "--json", str(out), "--html", str(tmp_path / "r.html")])
    cause = json.loads(out.read_text())["causes"][0]
    assert code == 0
    assert cause["failing"]["condition"]["clock"] == "2025-03-01T04:00:01+00:00"
    assert cause["matches_ci"] is True
    assert cause["same_message"] is True
    assert "Same error as the CI failure" in capsys.readouterr().out
