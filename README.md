# Shakedown

**Takes a flaky pytest failure from GitHub Actions, makes it happen on your machine, and shows what triggers it.**

```console
$ shakedown scan aio-libs/aiohttp        # tests that failed, then passed on the same commit
$ shakedown diagnose --cases shakedown-cases.json

CAUSE: Test-order dependence
  failed 10/10  after test_prices.py::test_euro_prices
  failed 0/10  alone, nothing changed
  reproduce it:
    shakedown run test_prices.py::test_default_currency --after test_prices.py::test_euro_prices
```

(The diagnosis shown is from `shakedown demo`, not from aiohttp.)

## Install

```console
pip install git+https://github.com/mobin14012/pytest-shakedown   # Python 3.10+
shakedown demo          # about a minute; also: demo hash | rng | clock | threads | copies
```

`scan` also needs the [GitHub CLI](https://cli.github.com), signed in.

## How it works

1. **Scan.** A job that failed and then passed when re-run on the same commit is proof of a flake. Shakedown
   reads those logs for the failed test, its error, the time, the random seed and the tests that ran before it
   (on the same pytest-xdist worker, if there were several). Order needs a log made with `pytest -v`.
2. **Screen.** It runs the test in fresh processes, changing one thing at a time. The CI failure's own order,
   seed and clock are tried first.
3. **Confirm.** The most suspicious setting and its opposite each get 10 new runs. A cause is reported only if
   the failure rates differ by Fisher's exact test, corrected for the number of conditions. For test order,
   delta debugging first finds the smallest set of tests that matters.
4. **Compare.** The local error type is checked against the CI one, and a mismatch is reported.

| Axis | What is changed |
|---|---|
| `order` | which tests run first |
| `hash` | `PYTHONHASHSEED` |
| `rng` | seed of `random` and NumPy's global generator |
| `clock` | the date and time (leap day, new year, weekend, the CI failure's time) |
| `tz` | the local timezone |
| `network` | non-local connections blocked, or delayed |
| `threads` | new threads start late |
| `copies` | several copies run at once |
| `load` | every CPU core kept busy |

`--explain MODEL` adds a plain-English summary from a local [Ollama](https://ollama.com) model. The model only
rewords the result; it does not pick the cause.

**Your tests really run**, up to a few hundred times and sometimes several at once. Don't point Shakedown at
tests that touch production systems, and only diagnose projects whose code you trust.

## Results so far

`benchmark/run.py`: 18 of 18 correct on 13 tests with a known cause, 4 healthy tests, and 1 flake with an
unsupported cause (the right answer there is "don't know"). The cases are small, synthetic and written by the
tool's author, so this shows that the method works, not how accurate it is on real projects. That still has to
be measured, for example on the dataset from
[An Empirical Study of Flaky Tests in Python](https://zenodo.org/records/4659936).

## Limits

- Not controlled: `uuid4`, `secrets` and `os.urandom`, asyncio scheduling, and differences in OS or
  dependency versions between CI and your machine.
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
pytest                                    # under a minute
python benchmark/run.py --quick           # a few minutes
```
