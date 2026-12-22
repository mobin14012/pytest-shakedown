"""pytest plugin loaded inside every experiment subprocess.

Standalone on purpose: it runs in the *target project's* interpreter, which may
not have shakedown installed. It reads its settings from the SHAKEDOWN_PROBE
environment variable and writes what happened to a JSON file.
"""
import json
import os
import random
import sys
import threading
import time

import pytest

CFG = json.loads(os.environ.get("SHAKEDOWN_PROBE", "{}"))
RESULT = {"collected": [], "ran": [], "outcomes": {}, "collect_errors": []}
_traveller = None


def _seed():
    seed = CFG.get("rng_seed")
    if seed is None:
        return
    random.seed(seed)
    numpy = sys.modules.get("numpy")
    if numpy is not None:
        numpy.random.seed(seed % 2**32)


def _is_local(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    return host in (None, "", "localhost", "::1", "0.0.0.0", "::") or str(host).startswith("127.")


def _patch_network(mode):
    import socket

    real_connect = socket.socket.connect
    real_lookup = socket.getaddrinfo

    def gate(host):
        if _is_local(host):
            return
        if mode == "block":
            raise ConnectionRefusedError(f"network blocked by shakedown: {host}")
        time.sleep(float(mode))

    def connect(self, address):
        if isinstance(address, tuple):
            gate(address[0])
        return real_connect(self, address)

    def getaddrinfo(host, *args, **kwargs):
        gate(host)
        return real_lookup(host, *args, **kwargs)

    socket.socket.connect = connect
    socket.getaddrinfo = getaddrinfo


def _patch_threads(delay):
    """Make every new thread start its work late: a legal, unlucky schedule."""
    real_start = threading.Thread.start
    real_sleep = time.sleep

    def start(self):
        original = self.run

        def delayed_run():
            real_sleep(delay)
            original()

        self.run = delayed_run
        return real_start(self)

    threading.Thread.start = start


def pytest_configure(config):
    _seed()
    if CFG.get("network"):
        _patch_network(CFG["network"])
    if CFG.get("thread_delay"):
        _patch_threads(float(CFG["thread_delay"]))


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    RESULT["collected"] = [i.nodeid for i in items]
    wanted = CFG.get("select")
    if wanted is None:
        return
    by_id = {i.nodeid: i for i in items}
    chosen = [by_id[n] for n in wanted if n in by_id]
    keep = {i.nodeid for i in chosen}
    dropped = [i for i in items if i.nodeid not in keep]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = chosen


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    global _traveller
    # Every test gets its own copy of the clock/seed, so tests that run before
    # the victim don't shift what the victim sees.
    if CFG.get("clock"):
        import datetime

        import time_machine

        if _traveller:
            _traveller.stop()
        when = datetime.datetime.fromisoformat(CFG["clock"])
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        _traveller = time_machine.travel(when, tick=True)
        _traveller.start()
    _seed()


def pytest_runtest_teardown(item, nextitem):
    global _traveller
    if _traveller:
        _traveller.stop()
        _traveller = None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    if report.when == "setup":
        RESULT["ran"].append(item.nodeid)
    entry = RESULT["outcomes"].setdefault(
        item.nodeid, {"outcome": "passed", "type": None, "message": None}
    )
    if report.outcome == "failed" and entry["outcome"] != "failed":
        entry["outcome"] = "failed"
        if call.excinfo is not None:
            entry["type"] = call.excinfo.type.__name__
            entry["message"] = str(call.excinfo.value)[:500]
    elif report.outcome == "skipped" and entry["outcome"] == "passed":
        entry["outcome"] = "skipped"


def pytest_collectreport(report):
    if report.failed:
        RESULT["collect_errors"].append(f"{report.nodeid}: {str(report.longrepr)[-500:]}")


def pytest_sessionfinish(session):
    if CFG.get("out"):
        with open(CFG["out"], "w", encoding="utf-8") as fh:
            json.dump(RESULT, fh)
