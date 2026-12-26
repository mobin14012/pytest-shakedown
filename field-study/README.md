# Field study, December 2026

`shakedown scan` on 171 well-known Python projects, 80 before 23 December and 91 on 26 December, reading at
most 25 failed jobs from each:

- 2,664 CI runs had passed only after a re-run. 123 job lists or logs were no longer available.
- 242 tests in 46 projects failed and then passed on the same commit. They are listed in
  [flaky-tests.csv](flaky-tests.csv) with links to the CI jobs.

A test in that list is not always at fault. In a few runs the whole environment was broken and dozens of
tests failed together: tornado and poetry account for 79 of the 242. Since version 0.2, `scan` ranks such mass
failures last.

I looked closely at six of them.

## Hypothesis: a flaky test, cause found and fixed

`test_one_of_bundle_and_other_strategy_draws_from_either` failed CI six times between 27 November and
17 December. Hypothesis turns off a random subset of a state machine's rules in each example. This test needs
two rules to be on together, and occasionally that happens in none of its 50 examples.

- It failed for 1 of 651 seeds in a separate script.
- From the CI case, `shakedown diagnose` found a seed that fails 10 of 10 fresh runs, against 0 of 10 for
  another seed, with the error type CI reported.
- [hypothesis.patch](hypothesis.patch) merges the two rules into one. The failing seed then passes 10 of 10,
  as did all 596 other seeds tried.

```console
shakedown run tests/cover/test_stateful.py::test_one_of_bundle_and_other_strategy_draws_from_either --rng-seed 102
```

(At commit 4003edf23, in the `hypothesis` folder.)

## dramatiq: a bug in the library

`test_barriers_can_block[stub]` failed once, on free-threaded Python. The in-memory backend forgets a
notification that arrives just before a thread starts waiting, so `Barrier.wait` times out although every
party arrived. The Redis backend remembers it.

At first, Shakedown could not reproduce this: the gap is a few instructions wide, and no axis controlled
that. The cause came from reading the code and the CI traceback. That led to the `pauses` axis, which now finds
the place without help: a 0.2 s pause on entering `StubBackend.wait` fails 10 of 10 runs, against 0 of 10.
[dramatiq_repro.py](dramatiq_repro.py) widens the gap so that it happens every time, and
[dramatiq.patch](dramatiq.patch) fixes it, with a test that fails without the fix (at commit f9fa7da).

## Luigi: a flaky test, cause found

`test_sending_same_task_twice_without_cooldown_leads_to_double_run` failed 8 CI jobs with the same error
between 25 November and 19 December. A second run of a task has to look for a file just before the first run creates it,
but the sleeps in the test add up to 4 s for both events.

- In 30 logged runs, the test failed in exactly the 5 where the second run looked too late, by up to 0.05 s.
- `shakedown diagnose` with `pauses`: 10 of 10 runs fail with a pause, 2 of 10 without, with CI's error type.
- [luigi.patch](luigi.patch) starts the second run half a second earlier, in the middle of the time window. It then
  passed 35 of 35 (at commit 24a1d17).

## JupyterHub: a flaky test, cause found

`test_share_codes_api_revoke[shares!server=SERVER-code=CODE-204]` failed CI twice in December, and has been a
known flaky test since 2024. It builds a URL with `.replace("CODE", code).replace("ID", ...)`. When the random
code itself contains the letters "ID", the second `replace` damages it. That is so for about 1% of codes.

- From the CI case, `shakedown diagnose` found a seed that fails 10 of 10 fresh runs, against 0 of 10 for another
  seed, with the error type CI reported (at commit 259db93a).
- The damaged codes are visible in both CI logs: they contain `sc_1`, the text that replaces "ID".

There is no patch here, because JupyterHub does not accept AI-written contributions.

## openai-python: a flaky test, cause found

`test_async_google_auth_cancellation_stops_waiting_on_trio` failed 8 CI jobs on 22 and 23 December. It gives
authentication 0.3 s to start, but the library first imports `requests` and `google.auth` within that time. On half a CPU
it failed 6 of 6 runs, and 1 of 6 when those packages were already imported (at commit feea9da0). This was measured
with separate scripts, not with Shakedown.

## rq: not reproduced

`test_stopped_job_records_ended_at` relies on fixed sleeps, but it passed every run here, even under heavy
CPU load.

## Status

As of 26 December 2026:

- Hypothesis: [pull request 5071](https://github.com/HypothesisWorks/hypothesis/pull/5071), merged on 24 December 2026
- dramatiq: [issue 932](https://github.com/Bogdanp/dramatiq/issues/932), awaiting a reply
- Luigi: [pull request 3536](https://github.com/spotify/luigi/pull/3536), awaiting a reply
- openai-python: [issue 4562](https://github.com/openai/openai-python/issues/4562), awaiting a reply
- JupyterHub: known as [issue 4830](https://github.com/jupyterhub/jupyterhub/issues/4830); the cause has not been reported there yet
