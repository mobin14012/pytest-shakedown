<div align="center">

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/header-dark.svg">
    <img src="docs/header-light.svg" width="620" alt="Shakedown. With random seed 102 a test failed 10 of 10 runs, with random seed 5 it failed 0 of 10.">
  </picture>
</p>

<p><b>Takes a flaky pytest failure from GitHub Actions, makes it happen on your machine, and shows what triggers it.</b></p>

[![Tests](https://img.shields.io/github/actions/workflow/status/mobin14012/pytest-shakedown/tests.yml?branch=main&label=tests)](https://github.com/mobin14012/pytest-shakedown/actions/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-257de0)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-5a6b74)](LICENSE)

[Quick start](#quick-start) ·
[Real projects](#used-on-real-projects) ·
[How it works](#how-it-works) ·
[Accuracy](#accuracy) ·
[Field study](field-study/README.md) ·
[Beginner's guide (PDF)](docs/Shakedown-Explained.pdf)

</div>

## Why

A flaky test sometimes fails and sometimes passes, although the code is the same. You press "re-run", it passes, and nobody
learns why. On your own machine it may never fail.

Shakedown reads the failure from the CI log and runs the test again under controlled conditions, changing one thing at a
time. When one condition makes it fail every time, and the opposite never does, you have the cause and a command that
reproduces it.

## Example

A test in [Hypothesis](https://github.com/HypothesisWorks/hypothesis) failed CI six times in three weeks. It fails about
once in 650 runs. Shakedown found it, and a command that makes it fail every time:

```console
$ shakedown scan HypothesisWorks/hypothesis        # finds flaky tests in the CI history
$ shakedown diagnose --cases shakedown-cases.json

CAUSE: Unseeded randomness
  failed 10/10  random seed 102
  failed 0/10  random seed 5
  error: AssertionError: assert {'alternative'} == {'alternative', 'from bundle'}
  CI:    Same error type as the CI failure.
  reproduce it:
    shakedown run tests/cover/test_stateful.py::test_one_of_bundle_and_other... --rng-seed 102
```

<sub>Shortened. Run with <code>--axes rng --sweep 5000 --budget 3600</code>.</sub>

The fix was [reviewed and merged by a Hypothesis maintainer](https://github.com/HypothesisWorks/hypothesis/pull/5071).

<details>
<summary><b>See the HTML report for this test</b></summary>
<br>

![The HTML report: unseeded randomness, 10 of 10 runs failed with random seed 102 and 0 of 10 with random seed 5](docs/report.png)

</details>

## Quick start

```console
pip install git+https://github.com/mobin14012/pytest-shakedown
shakedown demo
```

The demo takes about a minute and diagnoses a small flaky test that comes with Shakedown. Then try your own project:

| Command | What it does |
|---|---|
| `shakedown check OWNER/REPO#123` | tells whether the failed tests of a pull request are its own fault |
| `shakedown scan OWNER/REPO` | finds flaky tests in a repository's GitHub Actions history |
| `shakedown diagnose --cases shakedown-cases.json` | replays the top failure that `scan` saved, and finds its cause |
| `shakedown diagnose TEST` | finds out what makes one test fail |
| `shakedown diagnose TEST --issue report.md` | also writes the text for a bug report |
| `shakedown run TEST --rng-seed 102` | runs a test under exact conditions |

`check` and `scan` also need the [GitHub CLI](https://cli.github.com), signed in.

> [!WARNING]
> **Your tests really run**, up to a few hundred times and sometimes several at once. Don't point Shakedown at tests that
> touch production systems, and only diagnose projects whose code you trust.

## Is my pull request to blame?

`shakedown check` takes a pull request with failed tests, and looks for the same failures on the main branch and in other
people's pull requests. This is a pull request to python-telegram-bot with three failed jobs:

```console
$ shakedown check python-telegram-bot/python-telegram-bot#5481

ONLY IN THIS PULL REQUEST: look at these first
  pytest (3.14, windows-latest)
    tests/_files/test_sticker.py::TestStickerSetWithRequest::test_add_sticker_to_set
      telegram.error.NetworkError: httpx.ConnectError:
      a connection failed: if you did not touch that code, run it once more

ALSO ON MASTER: not yours
  pytest (3.15, ubuntu-latest)
    tests/test_bot.py::TestBotWithRequest::test_send_close_date_default_tz[UTC]
      AttributeError: 'NoneType' object has no attribute 'astimezone'
      failed in 3 of 4 runs on master
  check-conformity (3.11, ubuntu-latest)
    tests/test_official/test_official.py::test_check_method[sendMessage]
      failed in 4 of 4 runs on master
```

<sub>Shortened. A test only counts as the same failure if its error is the same too.</sub>

## Used on real projects

| Project | Cause of the flaky test | Contribution | Status |
|---|---|---|---|
| **Hypothesis** | two random rules were not always active together | [Fix](https://github.com/HypothesisWorks/hypothesis/pull/5071) | **Merged** |
| **debugpy** (Microsoft) | attaching again while the last session was closing never connected: a real bug | [Fix](https://github.com/microsoft/debugpy/pull/2157) | Open |
| **PyRIT** (Microsoft) | Windows gave the number of a closed handle to another thread | [Fix](https://github.com/microsoft/PyRIT/pull/5719) | Open |
| **browser-use** | the test expected a folder to be deleted before its process had ended | [Fix](https://github.com/browser-use/browser-use/pull/6846) | Open |
| **Sphinx** | the test server had only 0.25 s to answer | [Fix](https://github.com/sphinx-doc/sphinx/pull/15032) | Open |
| **python-telegram-bot** | two offline tests contacted Telegram | [Fix](https://github.com/python-telegram-bot/python-telegram-bot/pull/5481) | Open |
| **Luigi** | two steps of a test happened at the same moment | [Fix](https://github.com/spotify/luigi/pull/3536) | Open |
| **OpenAI Python** | a slow import used up the 0.3 s time limit | [Report](https://github.com/openai/openai-python/issues/4562) | Cause confirmed by another user |
| **Prefect** | a message was delivered again before the worker disconnected | [Report](https://github.com/PrefectHQ/prefect/issues/24648) | Reported |
| **Celery** | one poll took longer than the 1 ms time limit | [Report](https://github.com/orgs/celery/discussions/11320) | Reported |
| **dramatiq** | a notification was lost just before a thread started waiting | [Report](https://github.com/Bogdanp/dramatiq/issues/932) | Reported |

`shakedown scan` found all of these tests, and `shakedown diagnose` found the cause in Hypothesis, Sphinx, Luigi, Prefect and
Celery. The other causes were found by reading the CI logs and the code.

The [field study](field-study/README.md) has the details:

- **First scan:** 171 well-known projects, with 242 flaky tests in 46 of them.
- **Second scan:** version 0.3 also compares branches. On 42 large projects, such as pandas, scikit-learn and Sphinx, it
  found 153 flaky tests in 30.
- **Third scan:** another 42 projects, with 250 flaky tests in 29 of them.
- **Cross-check:** in five cases checked so far (scikit-learn, Streamlit, CrewAI, MLflow, Reflex), the project fixed the
  same test in the same weeks.

## How it works

1. **Scan.** Find tests in the CI history that failed and passed without a change, and read their logs.
2. **Screen.** Run the test in fresh processes, changing one thing at a time. The CI failure's own order, seed and clock
   are tried first.
3. **Confirm.** Run the most suspicious setting and its opposite 10 more times each. A cause is reported only if the
   difference is statistically clear.
4. **Compare.** Check the local error against the one from CI, its type and its message. If they differ, keep looking, and
   say so in the report.

### What it changes

| Axis | What is changed |
|---|---|
| `order` | which tests run first, including random orders of the whole suite |
| `hash` | `PYTHONHASHSEED` |
| `rng` | seeds for `random`, NumPy, `uuid4` and `secrets`: 20 in fresh processes, then up to 500 quickly in one |
| `clock` | the date and time (leap day, new year, weekend, the CI failure's time) |
| `tz` | the local timezone |
| `network` | non-local connections blocked, or delayed |
| `threads` | new threads start late |
| `io` | data from sockets and pipes is handed over 0.3 s late |
| `copies` | several copies run at once |
| `pauses` | a 0.2 s pause at the start of one of the project's own functions, to find where a race is |
| `load` | every CPU core kept busy |

<details>
<summary><b>What counts as flaky in the CI history</b></summary>
<br>

Shakedown looks for three signs:

- a job failed, and passed when it was re-run on the same commit (proof)
- pytest itself ran the test again, and it passed (proof)
- a test failed with the same error on unrelated branches, while the same job passed in between most failures (probably flaky)

It reads those logs for the failed test, its error, the time, the random seed and the tests that ran before it (on the same
pytest-xdist worker, if there were several). Order needs a log made with `pytest -v`. It also says when the test's file or a
`conftest.py` was changed after the last failure, because then it may be fixed.

</details>

<details>
<summary><b>How a cause is confirmed</b></summary>
<br>

The failure rates of the two settings must differ by Fisher's exact test, corrected for the number of conditions tried. For
test order, delta debugging first finds the smallest set of tests that matters. The two settings take turns, so a network
outage in the middle does not look like a cause.

</details>

<details>
<summary><b>Writing a bug report</b></summary>
<br>

`shakedown diagnose TEST --issue report.md` writes the condition, the failure counts, the error, the CI job, and a command to
reproduce it. Where possible that is a plain `pytest` command, so the maintainers don't have to install Shakedown.

</details>

<details>
<summary><b>Explanations in plain English (optional AI)</b></summary>
<br>

An AI model can reword the result. It does not pick the cause.

```console
shakedown diagnose TEST --explain ollama:MODEL     # local, nothing leaves your computer
shakedown login                                    # sign in with ChatGPT in the browser, once
shakedown diagnose TEST --explain chatgpt          # or chatgpt:MODEL
```

ChatGPT works through OpenAI's [Codex CLI](https://github.com/openai/codex) (`npm install -g @openai/codex`), which does the
sign-in and keeps the tokens. It uses your ChatGPT plan's limits, and sends the test's name, its error message and the
diagnosis to OpenAI.

</details>

## Accuracy

Measured on 80 real flaky tests whose causes were established by the researchers of
[An Empirical Study of Flaky Tests in Python](https://zenodo.org/records/4450435) (Gruber et al., 2021):

<p>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/accuracy-dark.svg">
    <img src="docs/accuracy-light.svg" width="640" alt="Of 80 real flaky tests: 28 correct cause, 5 wrong cause, 47 don't know.">
  </picture>
</p>

- **When it names a cause, it is right 85% of the time** (28 of 33).
- **It finds the cause of 35%** (28 of 80). In 40 of the 47 "don't know" cases the test never failed on its own in the 10
  baseline runs, and nothing Shakedown tried made it fail reliably.

| Cause | Correct | Wrong | Don't know |
|---|---|---|---|
| Test order | 20 | 3 | 30 |
| Randomness | 7 | 1 | 9 |
| Network | 1 | 0 | 6 |
| Time, files | 0 | 1 | 2 |
| **Total** | **28** | **5** | **47** |

These numbers are for an earlier version, commit `9d2d43a`. The `pauses` and `io` axes are newer.

<details>
<summary><b>How this was measured</b></summary>
<br>

- **The tests.** 140 were taken from the study. The projects are from 2020 or earlier; 30 of the tests could not be run any
  more, and 30 now fail every time, mostly because a website is gone. That leaves 80.
- **No tuning on these tests.** The version was fixed before the first of the 140 results came in; bugs were only fixed using
  60 other tests from the dataset.
- **One flaw found later.** The results exposed an unfair comparison in the `copies` check, behind at least one of the wrong
  answers. It has been corrected since, and the numbers above have not been updated for it.
- **Newer axes.** `io` alone, on 60 other tests of the study, gave no false alarm in the 31 that could be judged.
- **Settings.** The time limit was 5 minutes per test, and the `load` axis was off.

[Every result](benchmark/dataset/results.csv) · [How it was run](benchmark/dataset/run.py)

A second, smaller benchmark ([`benchmark/run.py`](benchmark/run.py)) has 22 made-up tests, and serves as a regression check.

</details>

## Limits

- "Probably flaky" can be wrong: a test that breaks and gets repaired more than once looks the same.
- Not controlled: the order in which asyncio runs its tasks, and differences in OS or dependency versions between CI and your
  machine. `pauses` finds races only between two calls to the project's own Python functions.
- A pytest-randomly seed from CI is reused as a plain seed; its exact shuffle is not recreated.
- The CI comparison looks at the first line of the error, so two different problems with the same words count as a match.
- `check` reads GitHub Actions only. For a job without pytest results, such as a linter, it can only say whether the same job
  fails on the main branch too.
- GitHub deletes logs after a while (90 days by default).

## Related tools

[pytest-flakedoctor](https://pypi.org/project/pytest-flakedoctor/) and [whyflaky](https://pypi.org/project/whyflaky/) also
diagnose flaky tests by controlled re-runs, and [iPFlakies](https://github.com/ailen-wrx/python-ipflakies) finds and fixes
order dependence. They start from a test or suite on your machine. Shakedown starts from the failure CI recorded: it replays
that failure's conditions and checks that the local failure looks the same.

## Development

```console
pip install -e .
pytest                                    # about two minutes
python benchmark/run.py --quick           # a few minutes
python benchmark/dataset/run.py           # hours; needs Docker, and can be stopped and resumed
```

## License

[MIT](LICENSE)
