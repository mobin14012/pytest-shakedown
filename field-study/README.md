# Field study, December 2026

`shakedown scan` on 80 well-known Python projects, reading at most 25 failed jobs from each:

- 1,326 CI runs had passed only after a re-run. 57 job lists or logs were no longer available.
- 315 logs of failed jobs were read.
- 155 tests in 24 projects failed and then passed on the same commit. They are listed in
  [flaky-tests.csv](flaky-tests.csv) with links to the CI jobs.

A test in that list is not always at fault. In a few runs the whole environment was broken and dozens of
tests failed together: tornado and poetry account for 79 of the 155.

I looked closely at three of them.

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

Shakedown found this failure in the CI history but could not reproduce it: the gap is a few instructions
wide, and no axis controls that. The cause came from reading the code and the CI traceback.
[dramatiq_repro.py](dramatiq_repro.py) widens the gap so that it happens every time, and
[dramatiq.patch](dramatiq.patch) fixes it, with a test that fails without the fix (at commit f9fa7da).

## rq: not reproduced

`test_stopped_job_records_ended_at` relies on fixed sleeps, but it passed every run here, even under heavy
CPU load.

## Status

As of 24 December 2026:

- Hypothesis: [pull request 5071](https://github.com/HypothesisWorks/hypothesis/pull/5071), merged on 24 December 2026
- dramatiq: [issue 932](https://github.com/Bogdanp/dramatiq/issues/932), awaiting a reply
