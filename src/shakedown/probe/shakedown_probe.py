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
import weakref

import pytest

CFG = json.loads(os.environ.get("SHAKEDOWN_PROBE", "{}"))
RESULT = {"collected": [], "ran": [], "outcomes": {}, "collect_errors": [], "sweep": {}, "calls": []}
_traveller = None
_entropy_seed = 0
_entropy = random.Random(0)  # stands in for the OS's randomness when a seed is set
_real_seed = random.Random.seed
_generators = []  # weak references to generators that asked the OS for a seed
_created = 0


def _next_seed():
    global _created
    _created += 1
    return _entropy_seed * 1_000_003 + _created


def _reseed_generators():
    """Restart long-lived generators, as if this process had only just made them.

    Libraries like Hypothesis create one generator and keep it. Without this, a
    seed would mean something else in a sweep than in a fresh process.
    """
    global _created
    _created = 0
    _generators[:] = [ref for ref in _generators if ref() is not None]
    for ref in _generators:
        generator = ref()
        if generator is not None:
            _real_seed(generator, _next_seed())


def _patch_entropy():
    """Make generators that would seed themselves from the OS follow our seed."""

    def seed(self, a=None, version=2):
        if a is None:
            a = _next_seed()
            if not any(ref() is self for ref in _generators):
                _generators.append(weakref.ref(self))
        _real_seed(self, a, version)

    def urandom(size):
        return _entropy.getrandbits(8 * size).to_bytes(size, "big") if size else b""

    random.Random.seed = seed
    os.urandom = random._urandom = urandom  # uuid4 and secrets come through here


def _patch_numpy(numpy):
    real = numpy.random.default_rng

    def default_rng(seed=None):
        return real(_entropy.getrandbits(128) if seed is None else seed)

    default_rng.shakedown = True
    numpy.random.default_rng = default_rng


def _seed(seed):
    global _entropy_seed
    if seed is None:
        return
    _entropy_seed = seed
    _real_seed(_entropy, seed)
    _reseed_generators()
    random.seed(seed)
    numpy = sys.modules.get("numpy")
    if numpy is not None and hasattr(numpy, "random"):
        numpy.random.seed(seed % 2**32)
        if hasattr(numpy.random, "default_rng") and not hasattr(numpy.random.default_rng, "shakedown"):
            _patch_numpy(numpy)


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


LATE_EVENTS = 20  # per event loop, so that a chatty protocol still finishes


def _patch_io(delay):
    """Hand sockets and pipes over late when they become ready: a legal, unlucky schedule.

    Reaches everything built on `selectors` (asyncio, subprocess) and asyncio's own event loop on
    Windows. Timers still go off on time, so a test that sleeps and then expects a reply will fail.
    """
    import selectors

    clock, sleep = time.monotonic, time.sleep

    def late(real_select):
        def select(self, timeout=None):
            due = self.__dict__.setdefault("_shakedown_due", {})  # file descriptor -> when to hand it over
            end = float("inf") if timeout is None else clock() + max(timeout, 0)
            while True:
                left = end - clock()
                events = real_select(self, 0 if due else None if timeout is None else max(left, 0))
                now = clock()
                ready = []
                for key, mask in events:
                    if key.fd not in due and self.__dict__.setdefault("_shakedown_left", LATE_EVENTS):
                        self._shakedown_left -= 1
                        due[key.fd] = now + delay
                    if due.get(key.fd, 0) <= now:
                        due.pop(key.fd, None)
                        ready.append((key, mask))
                waiting = {key.fd for key, _ in events}
                for fd in [fd for fd in due if fd not in waiting]:
                    del due[fd]  # closed, or read by someone else
                if ready or now >= end or not due:
                    return ready
                sleep(max(min(0.01, end - now), 0))
        return select

    for cls in {c for c in vars(selectors).values() if isinstance(c, type) and "select" in vars(c)}:
        if cls is not selectors.BaseSelector:
            cls.select = late(cls.select)

    if sys.platform != "win32":
        return
    import _overlapped

    real_status, held, left = _overlapped.GetQueuedCompletionStatus, [], [LATE_EVENTS]

    def status(port, milliseconds):
        end = float("inf") if milliseconds == _overlapped.INFINITE else clock() + milliseconds / 1000
        while True:
            now = clock()
            mine = [h for h in held if h[1] == port]
            if mine and mine[0][0] <= now:
                held.remove(mine[0])
                return mine[0][2]
            until = min(end, mine[0][0] if mine else end) - now
            found = real_status(port, _overlapped.INFINITE if until == float("inf") else max(0, round(until * 1000)))
            if found is None:
                if clock() >= end:
                    return None
            elif left[0]:
                left[0] -= 1
                held.append((clock() + delay, port, found))
            else:
                return found

    _overlapped.GetQueuedCompletionStatus = status


PAUSES_PER_FUNCTION = 3  # enough to meet a race, without slowing a hot loop to a crawl
_LIBRARY = tuple({os.path.normcase(os.path.realpath(p)) + os.sep for p in (
    os.path.dirname(os.__file__), os.path.dirname(os.path.abspath(__file__)))})
_THIRD_PARTY = (os.sep + "site-packages" + os.sep, os.sep + "dist-packages" + os.sep)


class _Pauser:
    """Pause on entry to chosen functions: a legal, unlucky schedule at an exact place.

    Without `pause_at` it only records which functions the test calls, in the
    project and in the package under test.
    """

    def __init__(self, project, packages, points, seconds):
        self.root = os.path.realpath(project) + os.sep
        self.packages = [os.sep + p + os.sep for p in packages]
        self.points, self.seconds = frozenset(points or ()), seconds
        self.recording = not points
        self.names = {}  # code object -> name, or None when it is not ours
        self.hits = {}
        self.calls = {}
        self.sleep = time.sleep
        self.pid = os.getpid()

    def name(self, code):
        if code.co_filename.startswith("<"):  # built in, or made by exec
            return None
        path = os.path.realpath(code.co_filename)
        for package in self.packages:  # an installed copy of the project
            for library in _THIRD_PARTY:
                if library + package[1:] in path:
                    path = self.root + path.split(library, 1)[1]
        same = os.path.normcase(path)
        if (not same.startswith(os.path.normcase(self.root)) or any(part in path for part in _THIRD_PARTY)
                or same.startswith(_LIBRARY) or code.co_name in ("<module>", "<lambda>", "<genexpr>")
                or code.co_name.endswith("comp>")):
            return None
        qualname = getattr(code, "co_qualname", code.co_name)  # Python 3.11+
        return path[len(self.root):].replace(os.sep, "/") + ":" + qualname

    def point(self, code):
        """Like name(), but only for the points, and without touching the disk:
        that takes long enough to set off some races by itself."""
        qualname = getattr(code, "co_qualname", code.co_name)
        for point in self.points:
            path, _, function = point.rpartition(":")
            if function == qualname and ("/" + code.co_filename.replace(os.sep, "/")).endswith("/" + path):
                return point
        return None

    def __call__(self, frame, event, arg):
        # A forked child inherits this hook. Slowing it as well would hide a race
        # between the two processes.
        if event != "call" or os.getpid() != self.pid:
            return
        code = frame.f_code
        try:
            name = self.names[code]
        except KeyError:
            name = self.names[code] = self.name(code) if self.recording else self.point(code)
        if name is None:
            return
        if self.recording:
            if name not in self.calls:
                self.calls[name] = True
        else:
            hits = self.hits[name] = self.hits.get(name, 0) + 1
            if hits <= PAUSES_PER_FUNCTION and self.seconds:
                self.sleep(self.seconds)

    def start(self):
        # Also reach threads that a fixture has already started (Python 3.12+).
        getattr(threading, "setprofile_all_threads", threading.setprofile)(self)
        sys.setprofile(self)

    def stop(self):
        sys.setprofile(None)
        getattr(threading, "setprofile_all_threads", threading.setprofile)(None)
        RESULT["calls"] = list(self.calls)


_pauser = None


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_call(item):
    if _pauser is None or item.nodeid != CFG.get("victim"):
        yield
        return
    _pauser.start()
    try:
        yield
    finally:
        _pauser.stop()


def pytest_configure(config):
    global _pauser
    if CFG.get("record_calls") or CFG.get("pause_at"):
        _pauser = _Pauser(CFG["project"], CFG["packages"], CFG.get("pause_at"), CFG.get("pause") or 0)
    if CFG.get("rng_seed") is not None or CFG.get("sweep"):
        _patch_entropy()
    _seed(CFG.get("rng_seed"))
    if CFG.get("network"):
        _patch_network(CFG["network"])
    if CFG.get("thread_delay"):
        _patch_threads(float(CFG["thread_delay"]))
    if CFG.get("io_delay"):
        _patch_io(float(CFG["io_delay"]))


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
    _seed(CFG.get("rng_seed"))
    if CFG.get("out") and item.nodeid == CFG.get("victim"):
        open(CFG["out"] + ".started", "w").close()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_protocol(item, nextitem):
    """Sweep mode: repeat one test under many seeds without leaving the process.

    Fast but not isolated, so the result is only a hint; the engine confirms it
    in fresh processes.
    """
    sweep = CFG.get("sweep")
    if not sweep:
        return None
    from _pytest.runner import runtestprotocol

    deadline = time.perf_counter() + CFG["sweep_seconds"]
    for seed in range(*sweep):
        if time.perf_counter() > deadline:
            break
        CFG["rng_seed"] = seed
        if hasattr(item, "_initrequest"):
            item._initrequest()
        reports = runtestprotocol(item, log=False, nextitem=None)
        failed = any(r.failed for r in reports)
        RESULT["sweep"][seed] = failed
        if len(set(RESULT["sweep"].values())) == 2:
            break
    return True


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
