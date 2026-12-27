# Shakedown

**Takes a flaky pytest failure from GitHub Actions, makes it happen on your machine, and shows what triggers it.**

A test in [Hypothesis](https://github.com/HypothesisWorks/hypothesis) failed CI six times in three weeks. It
fails about once in 650 runs. Shakedown found it, and a command that makes it fail every time:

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

The fix was [reviewed and merged by a Hypothesis maintainer](https://github.com/HypothesisWorks/hypothesis/pull/5071).

(Shortened; run with `--axes rng --sweep 5000 --budget 3600`. The cause and the fix are explained in the
[field study](field-study/README.md).)

![The HTML report for that test](docs/report.png)

New to flaky tests? Read the [6-page guide in simple English](docs/Shakedown-Explained.pdf).

## Install

```console
pip install git+https://github.com/mobin14012/pytest-shakedown   # Python 3.10+
shakedown demo          # about a minute; also: demo hash | rng | clock | threads | copies
```

`scan` also needs the [GitHub CLI](https://cli.github.com), signed in.

## How it works

1. **Scan.** Shakedown looks for three signs in the CI history:
   - a job failed, and passed when it was re-run on the same commit (proof)
   - pytest itself ran the test again, and it passed (proof)
   - a test failed on unrelated branches, while the same job passed in between most failures (probably flaky)

   It reads those logs for the failed test, its error, the time, the random seed and the tests that ran before it
   (on the same pytest-xdist worker, if there were several). Order needs a log made with `pytest -v`. It also
   says when the test's file or a `conftest.py` was changed after the last failure, because then it may be fixed.
2. **Screen.** It runs the test in fresh processes, changing one thing at a time. The CI failure's own order,
   seed and clock are tried first.
3. **Confirm.** The most suspicious setting and its opposite each get 10 new runs. A cause is reported only if
   the failure rates differ by Fisher's exact test, corrected for the number of conditions. For test order,
   delta debugging first finds the smallest set of tests that matters. The two settings take turns, so a
   network outage in the middle does not look like a cause.
4. **Compare.** The local error type is checked against the CI one, and a mismatch is reported.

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

## Reporting a flaky test

`shakedown diagnose TEST --issue report.md` writes the text for a bug report: the condition, the failure counts,
the error, the CI job, and a command to reproduce it. Where possible that is a plain `pytest` command, so the
maintainers don't have to install Shakedown.

## Explanations in plain English (optional)

An AI model can reword the result. It does not pick the cause.

```console
shakedown diagnose TEST --explain ollama:MODEL     # local, nothing leaves your computer
shakedown login                                    # sign in with ChatGPT in the browser, once
shakedown diagnose TEST --explain chatgpt          # or chatgpt:MODEL
```

ChatGPT works through OpenAI's [Codex CLI](https://github.com/openai/codex)
(`npm install -g @openai/codex`), which does the sign-in and keeps the tokens. It uses your ChatGPT plan's
limits, and sends the test's name, its error message and the diagnosis to OpenAI.

## Safety

**Your tests really run**, up to a few hundred times and sometimes several at once. Don't point Shakedown at
tests that touch production systems, and only diagnose projects whose code you trust.

## How accurate is it?

Tested on 140 real flaky tests from [An Empirical Study of Flaky Tests in Python](https://zenodo.org/records/4450435)
(Gruber et al., 2021), whose causes were established by the researchers. The projects are from 2020 or
earlier; 30 of the tests could not be run any more, and 30 now fail every time, mostly because a website is
gone. That leaves 80:

| Cause | Correct | Wrong | Don't know |
|---|---|---|---|
| Test order | 20 | 3 | 30 |
| Randomness | 7 | 1 | 9 |
| Network | 1 | 0 | 6 |
| Time, files | 0 | 1 | 2 |
| **Total** | **28** | **5** | **47** |

- **When it names a cause, it is right 85% of the time** (28 of 33).
- **It finds the cause of 35%** (28 of 80). In 40 of the 47 "don't know" cases the test never failed on its
  own in the 10 baseline runs, and nothing Shakedown tried made it fail reliably.

These numbers are for commit `9d2d43a`, which was fixed before the first of the 140 results came in; bugs were
only fixed using 60 other tests from the dataset. The results then exposed one more flaw, an unfair comparison
in the `copies` check behind at least one of the wrong answers. It has been corrected since, and the numbers above
have not been updated for it. The `pauses` and `io` axes are also newer than these numbers. `io` alone, on 60 other tests of the study, gave no false alarm in the 31 that could be judged. The time limit was 5 minutes per test, and the `load` axis was off.
[Every result](benchmark/dataset/results.csv) ·
[how it was run](benchmark/dataset/run.py)

A second, smaller benchmark (`benchmark/run.py`) has 22 made-up tests, and serves as a regression check.

In the [field study](field-study/README.md), scanning the CI history of 171 well-known projects found 242 flaky
tests in 46 of them. Version 0.3 also compares branches. On 42 large projects,
such as pandas, scikit-learn and Sphinx, it found 153 flaky tests in 30. In five cases checked so far
(scikit-learn, Streamlit, CrewAI, MLflow, Reflex), the project fixed the same test in the same weeks. So far the study has led to
[a fix merged into Hypothesis](https://github.com/HypothesisWorks/hypothesis/pull/5071). Awaiting a reply:
fixes for [Sphinx](https://github.com/sphinx-doc/sphinx/pull/15032),
[python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot/pull/5481) and
[Luigi](https://github.com/spotify/luigi/pull/3536), and reports for
[Prefect](https://github.com/PrefectHQ/prefect/issues/24648), [Celery](https://github.com/orgs/celery/discussions/11320),
[openai-python](https://github.com/openai/openai-python/issues/4562) and
[dramatiq](https://github.com/Bogdanp/dramatiq/issues/932).

## Limits

- "Probably flaky" can be wrong: a test that breaks and gets repaired more than once looks the same.
- Not controlled: the order in which asyncio runs its tasks, and differences in OS or dependency versions between CI and your
  machine. `pauses` finds races only between two calls to the project's own Python functions.
- A pytest-randomly seed from CI is reused as a plain seed; its exact shuffle is not recreated.
- The CI comparison looks at the error type only, so two different `AssertionError`s count as a match.
- GitHub deletes logs after a while (90 days by default).

## Related tools

[pytest-flakedoctor](https://pypi.org/project/pytest-flakedoctor/) and
[whyflaky](https://pypi.org/project/whyflaky/) also diagnose flaky tests by controlled re-runs, and
[iPFlakies](https://github.com/ailen-wrx/python-ipflakies) finds and fixes order dependence. They start from a
test or suite on your machine. Shakedown starts from the failure CI recorded: it replays that failure's
conditions and checks that the local failure looks the same.

## Development

```console
pip install -e .
pytest                                    # about two minutes
python benchmark/run.py --quick           # a few minutes
python benchmark/dataset/run.py           # hours; needs Docker, and can be stopped and resumed
```
