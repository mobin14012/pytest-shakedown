"""Scores Shakedown on small tests whose true cause is known.

    python benchmark/run.py [--jobs 8] [--quick]

These are synthetic and written by the tool's author, so treat the result as a
regression check, not as accuracy on real projects. The CPU-load axis is left
out: it would disturb the other cases running at the same time.
"""
import argparse
import json
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from shakedown.engine import AXES, Doctor
from shakedown.runner import Runner

IMPORTS = "import datetime, os, pathlib, random, socket, tempfile, threading, time, uuid\n"

# name -> (expected axis or None, test file; the test under study is `test_it`)
CASES = {
    "env var leaks from an earlier test": ("order", """
def test_a(): os.environ["MODE"] = "x"
def test_b(): pass
def test_it(): assert "MODE" not in os.environ
"""),
    "two tests needed to pollute": ("order", """
S = set()
def test_a(): S.add(1)
def test_b(): pass
def test_c(): S.add(2)
def test_it(): assert len(S) < 2
"""),
    "needs an earlier test to set up": ("order", """
S = {}
def test_a(): S["db"] = 1
def test_b(): pass
def test_it(): assert S["db"] == 1
"""),
    "polluter is collected later": ("order", """
S = []
def test_it(): assert not S
def test_b(): pass
def test_c(): S.append(1)
"""),
    "set order": ("hash", "def test_it(): assert list({'ab', 'cd', 'ef'})[0] != 'ab'"),
    "random, fails about 1 in 4": ("rng", "def test_it(): assert random.random() > 0.25"),
    "random collision in a sample": ("rng", """
def test_it():
    ids = [random.randrange(100) for _ in range(12)]
    assert len(set(ids)) == 12
"""),
    "leap day": ("clock", """
def test_it():
    today = datetime.date.today()
    today.replace(year=today.year + 1)
"""),
    "weekend": ("clock", "def test_it(): assert datetime.date.today().weekday() < 5"),
    "local date against UTC date": ("tz", """
def test_it():
    moment = datetime.datetime(2025, 6, 11, 12, 30, tzinfo=datetime.timezone.utc)
    assert moment.astimezone().day == 11
"""),
    "looks up a real host": ("network", "def test_it(): socket.getaddrinfo('example.com', 80)"),
    "sleep instead of join": ("threads", """
def test_it():
    out = []
    threading.Thread(target=lambda: out.append(1)).start()
    time.sleep(0.1)
    assert out
"""),
    "fixed file name in the temp folder": ("copies", """
def test_it():
    path = pathlib.Path(tempfile.gettempdir(), "shakedown-benchmark.lock")
    with open(path, "x"):
        time.sleep(1)
    path.unlink()
"""),
    # Healthy tests that touch the same APIs: naming any cause here is a false alarm.
    "signal lost if it comes too early": ("pauses", """
cond = threading.Condition()
started = threading.Event()
def wait_for_signal():
    with cond: return cond.wait(0.8)
def test_it():
    got = []
    t = threading.Thread(target=lambda: (started.set(), got.append(wait_for_signal())))
    t.start(); started.wait(); time.sleep(0.1)
    with cond: cond.notify_all()
    t.join()
    assert got == [True]
"""),
    "sleeps, then expects the reply": ("io", """
import asyncio
async def echo(reader, writer):
    writer.write(await reader.read(9)); writer.close()
async def ask():
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
    got = []
    async def listen(): got.append(await reader.read(9))
    task = asyncio.create_task(listen())
    writer.write(b"hi")
    await asyncio.sleep(0.2)
    writer.close(); server.close(); task.cancel()
    return got
def test_it(): assert asyncio.run(ask()) == [b"hi"]
"""),
    "healthy: waits for the reply": (None, """
import asyncio
async def echo(reader, writer):
    writer.write(await reader.read(9)); writer.close()
async def ask():
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
    writer.write(b"hi")
    reply = await reader.read(9)
    writer.close(); server.close()
    return reply
def test_it(): assert asyncio.run(ask()) == b"hi"
"""),
    "healthy: signal is remembered": (None, """
ready = threading.Event()
def wait_for_signal(): return ready.wait(5)
def test_it():
    got = []
    t = threading.Thread(target=lambda: got.append(wait_for_signal()))
    t.start(); ready.set(); t.join()
    assert got == [True]
"""),
    "healthy: seeded random": (None, "def test_it(): assert random.Random(4).random() < 0.5"),
    "healthy: sorted set": (None, "def test_it(): assert sorted({'b', 'a'}) == ['a', 'b']"),
    "healthy: joined thread": (None, """
def test_it():
    out = []
    t = threading.Thread(target=lambda: out.append(1)); t.start(); t.join()
    assert out
"""),
    "healthy: aware datetimes": (None, """
def test_it():
    now = datetime.datetime.now(datetime.timezone.utc)
    assert now + datetime.timedelta(days=1) > now
"""),
    "uuid4, which uses the system's randomness": ("rng", "def test_it(): assert uuid.uuid4().bytes[0] >= 128"),
}


def score(item, confirm, seeds):
    name, (expected, source) = item
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "test_case.py").write_text(IMPORTS + source, encoding="utf-8")
        axes = [a for a in AXES if a != "load"]
        d = Doctor(Runner(tmp), "test_case.py::test_it", axes=axes, confirm=confirm, seeds=seeds).diagnose()
    found = d.causes[0].axis if d.causes else None
    return {"case": name, "expected": expected, "found": found, "verdict": d.verdict,
            "runs": d.runs, "seconds": round(d.seconds)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--confirm", type=int, default=10)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--quick", action="store_true", help="fewer runs per case; for routine checks")
    parser.add_argument("--only", default="", help="cases whose name contains this")
    parser.add_argument("--json")
    args = parser.parse_args()
    if args.quick:
        args.confirm, args.seeds = 6, 12
    cases = [c for c in CASES.items() if args.only in c[0]]
    started = time.monotonic()
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(lambda c: score(c, args.confirm, args.seeds), cases))
    for r in rows:
        mark = "ok  " if r["found"] == r["expected"] else "MISS"
        print(f"{mark} {r['case']:<40} expected {r['expected'] or '-':<8} found {r['found'] or '-':<8}"
              f" {r['runs']:>4} runs {r['seconds']:>4}s")
    right = sum(r["found"] == r["expected"] for r in rows)
    print(f"{right}/{len(rows)} correct in {time.monotonic() - started:.0f}s")
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return right != len(rows)


if __name__ == "__main__":
    raise SystemExit(main())
