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

## Second scan, with version 0.3

Many large projects never press "re-run", so the first scan found nothing in 47 of the most famous ones. Version 0.3
reads the history of each workflow separately, and also looks for tests that fail on unrelated branches while the same
job passes in between. On 26 and 27 December it scanned 42 large projects and read 1,820 job logs from the last
90 days:

- 153 flaky tests in 30 projects, listed in [second-scan.csv](second-scan.csv)
- 110 of them are proven (they passed on a re-run or on pytest's own retry), and 43 are probably flaky
- 187 more failed only together with over 10 others, and are not counted

The scanner's findings can be compared with what the projects did in the same weeks. These five were fixed there
independently of this scan:

| Test | Seen by the scanner | Fixed in the project |
|---|---|---|
| scikit-learn `test_balance_property` | 3 branches, 1 to 3 December | [35599](https://github.com/scikit-learn/scikit-learn/pull/35599), 3 December |
| Streamlit `test_disconnect_file_watchers` | 2 re-runs, 23 December | [18595](https://github.com/streamlit/streamlit/pull/18595), 24 December |
| CrewAI `test_infrastructure_flows_do_not_pollute_outcome_signals` | 2 re-runs, 20 and 21 December | [11213](https://github.com/crewAIInc/crewAI/pull/11213), 21 December |
| MLflow `test_async_bulk_export` | 2 re-runs, 8 and 16 December | [29456](https://github.com/mlflow/mlflow/pull/29456), 24 December |
| Reflex `test_parse_requirement` | 10 re-runs on 9 branches, 19 to 21 December | [8426](https://github.com/reflex-dev/reflex/pull/8426), 23 December |

This does not say how many of the "probably flaky" ones are wrong. At first the scanner only asked for one passing run
between the failures. Then it also listed tests that were simply broken for some days, such as `test_hits` in networkx and
several in Keras after a new version of PyTorch. Now the job must have passed in between most of the failures.

## Third scan

On 27 December, version 0.3 scanned another 42 well-known projects, such as SciPy, polars and several from Microsoft, and
read 1,478 job logs:

- 250 flaky tests in 29 projects, listed in [third-scan.csv](third-scan.csv)
- 212 of them are proven, and 38 are probably flaky

Version 0.4 is stricter: a test that failed on unrelated branches must have failed with the same error. 13 of the 81
"probably flaky" tests in the second and third scan do not meet this. Some of the proven ones only failed because a server on
the internet was down, for example SciPy's `test_ascent`. Version 0.4 ranks those last.

Two more tests turned out to have a fix proposed by somebody else, independently of this scan: `test_metadata_is_cached` in
Hugging Face Datasets ([9410](https://github.com/huggingface/datasets/pull/9410), 26 December) and
`test_many_distinct_unknown_helpers_are_found_in_bounded_time` in Superset
([48729](https://github.com/apache/superset/pull/48729), 26 December).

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

## Celery: a flaky test, cause found

`test_AsyncResult::test_get_timeout` failed 4 CI jobs on PyPy between 1 and 23 December, one of them on the main branch.
It gives a lookup 1 ms, and then checks the argument of a mocked `sleep`. If the lookup alone takes longer than 1 ms,
`sleep` is never called.

- Repeated in one process, it failed 25 of 2000 times on PyPy 3.11 and 1 of 3000 times on CPython 3.12. With a limit of
  1 s, which costs no time because `sleep` is mocked, it failed 0 of 2000 and 0 of 3000 times (at commit a81ddb8).
- From the CI case, `shakedown diagnose` with `pauses` named the function: a pause on entering
  `BaseKeyValueStoreBackend._get_key_for` fails 10 of 10 runs, against 0 of 10, with CI's error type.

## Sphinx: a flaky test, cause found

`test_linkcheck_case_sensitivity` failed 8 CI jobs on 7 branches between 4 and 20 December, always on free-threaded
Python. Its local web server has to answer within 0.25 s. That limit had been added because the test was slow on Windows
for an unknown reason.

- `shakedown diagnose` with `threads`: 10 of 10 runs fail when threads start 0.3 s late, 0 of 10 without, with CI's error
  type (at commit 456bf30).
- The unknown reason: the server listens on IPv4 only, but `localhost` is tried as `::1` first, and on Windows that takes
  2 s to fail.
- [sphinx.patch](sphinx.patch) makes the test use IPv4 and removes the limit. The test then passed 10 of 10 runs with late
  threads, and the whole file takes 11 s instead of 45 s on Windows.

## python-telegram-bot: two flaky tests, cause found

`test_schedule_job_exception` and `test_no_running_job_queue_warning[False]` failed in 5 CI jobs on 20 and 25 December,
one of them on the main branch, with `NetworkError` or `TimedOut`. Tests in that folder are meant to work offline, but
these two build a new application from the bot's token, and that contacts Telegram's server.

[python-telegram-bot.patch](python-telegram-bot.patch) gives them the offline bot. Without a network they fail 10 of 10
times before, and 0 of 10 times after (at commit 1cfa17d).

## Prefect: a flaky test, cause found

`test_disconnect_redelivers_after_lease_expiry` failed on three branches on 22 and 23 December with `assert 3 == 2`. A
message is lent to a worker for 0.05 s. When the first worker is still connected after that, it correctly gets the message a
second time, and the test counts one delivery too many. All three CI logs show this order.

- From the CI case, `shakedown diagnose` with `pauses` finds two functions to slow down by 0.2 s: 10 of 10 runs fail with
  CI's error, against 0 of 10 with a pause of 0 s (at commit 07bc6a2).
- Without Shakedown, a pause of 0.1 s before the disconnect makes it fail 10 of 10 times with the same error.
- This test also improved Shakedown. Another pause makes the test hang, and version 0.3 at first went after that. Now it
  only follows failures with CI's error type, when that is known.

## rq: not reproduced

`test_stopped_job_records_ended_at` relies on fixed sleeps, but it passed every run here, even under heavy
CPU load.

## Status

As of 28 December 2026:

- Hypothesis: [pull request 5071](https://github.com/HypothesisWorks/hypothesis/pull/5071), merged on 24 December 2026
- dramatiq: [issue 932](https://github.com/Bogdanp/dramatiq/issues/932), awaiting a reply
- Luigi: [pull request 3536](https://github.com/spotify/luigi/pull/3536), awaiting a reply
- openai-python: [issue 4562](https://github.com/openai/openai-python/issues/4562); another user confirmed the cause and wrote a fix
- Sphinx: [pull request 15032](https://github.com/sphinx-doc/sphinx/pull/15032), awaiting a reply
- python-telegram-bot: [pull request 5481](https://github.com/python-telegram-bot/python-telegram-bot/pull/5481), awaiting a reply
- debugpy: [pull request 2157](https://github.com/microsoft/debugpy/pull/2157), awaiting review
- PyRIT: [pull request 5719](https://github.com/microsoft/PyRIT/pull/5719), awaiting review
- browser-use: [pull request 6846](https://github.com/browser-use/browser-use/pull/6846), awaiting review
- Prefect: [issue 24648](https://github.com/PrefectHQ/prefect/issues/24648), awaiting a reply
- Celery: [discussion 11320](https://github.com/orgs/celery/discussions/11320), awaiting a reply
- JupyterHub: known as [issue 4830](https://github.com/jupyterhub/jupyterhub/issues/4830); the cause has not been reported there yet
