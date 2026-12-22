"""Widen the gap between 'I have arrived' and 'I am waiting' for the first thread only."""
import threading, time
from dramatiq.rate_limits import Barrier
from dramatiq.rate_limits.backends import StubBackend
class Slow(StubBackend):
    def wait(self, key, timeout):
        time.sleep(0.05)               # the other thread arrives and notifies in here
        return super().wait(key, timeout)
b = Barrier(Slow(), "k", ttl=30000); b.create(parties=2)
out = []
ts = [threading.Thread(target=lambda: out.append(b.wait(timeout=2000))) for _ in range(2)]
t0 = time.time(); [t.start() for t in ts]; [t.join() for t in ts]
print("both parties arrived; wait() returned", sorted(out), f"after {time.time()-t0:.2f}s")
