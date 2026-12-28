"""Terminal, HTML and Markdown views of a diagnosis."""
from __future__ import annotations

import os
import shlex
import subprocess
from html import escape

from . import check
from .engine import ADVICE
from .logs import connection
from .runner import Condition, ShakedownError
from .stats import wilson

HOME = "https://github.com/mobin14012/pytest-shakedown"

VERDICTS = {
    "cause-found": "Cause found",
    "always-fails": "Fails every time, so it is broken here rather than flaky",
    "flaky-unexplained": "Flaky, but no tested condition explains it",
    "not-reproduced": "Could not make it fail",
}


def command(nodeid, condition):
    argv = ["shakedown", "run", nodeid, *condition.flags()]
    return subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)


def plain_command(nodeid, condition):
    """The same without Shakedown, where one ordinary command is enough. For people who don't have it."""
    if condition.hash_seed is not None and condition == Condition(hash_seed=condition.hash_seed):
        return f"PYTHONHASHSEED={condition.hash_seed} pytest {shlex.quote(nodeid)}"
    if condition.tz and condition == Condition(tz=condition.tz):
        return f"TZ={condition.tz} pytest {shlex.quote(nodeid)}"
    if condition.after and condition == Condition(after=condition.after):
        return shlex.join(["pytest", *condition.after, nodeid])
    return None


def _ci_note(cause):
    if cause.matches_ci is None:
        return None
    if cause.same_message:
        return "Same error as the CI failure."
    if cause.matches_ci:
        return "Same error type as the CI failure, but a different message, so check that it is the same problem."
    return "Different error type from the CI failure, so this may not be what broke CI."


def text(d):
    lines = ["", d.nodeid, "=" * min(len(d.nodeid), 78)]
    if not d.causes:
        base = d.baseline
        lines += [VERDICTS[d.verdict], f"  alone: {base.fails}/{base.n} runs failed"]
    for cause in d.causes:
        low, _ = wilson(cause.failing.fails, cause.failing.n)
        lines += [
            f"CAUSE: {cause.title}",
            f"  failed {cause.failing.fails}/{cause.failing.n}  {cause.failing.condition.describe()}",
            f"  failed {cause.passing.fails}/{cause.passing.n}  {cause.passing.condition.describe()}",
            f"  p = {cause.p_value:.1g}; true failure rate is at least {low:.0%} (95% confidence)",
        ]
        error = next(o for o in cause.failing.outcomes if o.failed)
        if error.type:
            first = (error.message or "").splitlines()[:1]
            lines.append(f"  error: {error.type}: {first[0] if first else ''}")
        if _ci_note(cause):
            lines.append(f"  CI:    {_ci_note(cause)}")
        lines += [f"  fix:   {ADVICE[cause.axis]}", "  reproduce it:",
                  f"    {command(d.nodeid, cause.failing.condition)}", ""]
    if d.explanation:
        lines += ["In plain words (written by AI):", d.explanation, ""]
    lines += [f"skipped {s}" for s in d.skipped]
    if d.out_of_budget:
        lines.append("Stopped at the time budget before trying everything. Raise it with --budget.")
    lines.append(f"{d.runs} runs in {d.seconds:.0f}s")
    return "\n".join(lines)


def markdown(d):
    """The start of a bug report: what was measured, without guessing at the fix."""
    if not d.causes:
        raise ShakedownError("no cause was found, so there is nothing to report")
    cause = d.causes[0]
    error = next(o for o in cause.failing.outcomes if o.failed)
    said = f"{error.type}: {error.message}".strip().splitlines()[0]
    lines = [f"`{d.nodeid}` is flaky.", "", f"**What makes it fail:** {cause.title.lower()}", "",
             "| Condition | Failed runs |", "|---|---|"]
    for trial in (cause.failing, cause.passing):
        what = trial.condition.describe().replace("|", "\\|")
        lines.append(f"| {what} | {trial.fails} of {trial.n} |")
    lines += ["", "Every run was a new process, and the two conditions took turns.", "", "```", said, "```", ""]
    if d.ci and d.ci.get("url"):
        lines += [f"It failed in CI as well: {d.ci['url']}. {_ci_note(cause) or ''}".rstrip(), ""]
    lines += ["**To reproduce:**", "", "```console"]
    if plain := plain_command(d.nodeid, cause.failing.condition):
        lines.append(plain)
    else:
        lines += [f"pip install git+{HOME}", command(d.nodeid, cause.failing.condition)]
    return "\n".join([*lines, "```", "", f"Measured with [Shakedown]({HOME}).", ""])


SHOWN = 5  # tests of one job with the same answer to list


def pull_request(result):
    """Terminal view of `shakedown check`."""
    base = result["base"]
    titles = {check.ONLY_HERE: "ONLY IN THIS PULL REQUEST: look at these first",
              check.UNKNOWN: "JOBS WITHOUT TEST RESULTS: read their logs",
              check.OUTSIDE: "A SERVER ON THE INTERNET WAS DOWN OR BUSY: run these again",
              check.OTHERS: "ALSO IN OTHER PEOPLE'S PULL REQUESTS: probably not yours",
              check.BASE: f"ALSO ON {base.upper()}: not yours"}
    lines = ["", f"{result['repo']}#{result['number']}  (commit {result['commit'][:9]})"]
    for verdict, title in titles.items():
        section = []
        for job in result["jobs"]:
            items = [t for t in job["tests"] or [job] if t["verdict"] == verdict]
            if not items:
                continue
            section += ["", f"  {job['job']}", f"  {job['url']}"]
            for item in items[:SHOWN]:
                section.append(f"    {item.get('test') or 'no failed tests in the log'}")
                if item.get("message"):
                    section.append(f"      {item['message'].splitlines()[0][:110]}")
                if verdict == check.BASE:
                    section.append(f"      failed in {len(item['on_base'])} of {job['base_runs']} runs on {base}, "
                                   f"for example {item['on_base'][0]}")
                elif verdict == check.OTHERS:
                    section.append(f"      failed on {len(item['on_others'])} other branch(es), "
                                   f"for example {item['on_others'][0]}")
                elif job["base_runs"]:
                    section.append(f"      did not fail like this in the last {job['base_runs']} run(s) on {base}")
                else:
                    section.append(f"      this job has not run on {base} lately, so there is less to compare with")
                if verdict == check.ONLY_HERE and connection(item.get("message")):
                    section.append("      a connection failed: if you did not touch that code, run it once more")
                if item.get("changed_here"):
                    section.append("      this pull request changes that test file")
            if len(items) > SHOWN:
                section.append(f"    and {len(items) - SHOWN} more")
        if section:
            lines += ["", title, *section]
    if not result["jobs"]:
        lines += ["", "No failed GitHub Actions jobs."]
    if result["waiting"]:
        lines += ["", f"{result['waiting']} workflow(s) wait until a maintainer allows them to run."]
    if result["unfinished"]:
        lines += ["", f"{result['unfinished']} workflow(s) have not finished yet."]
    return "\n".join(lines)


CSS = """
:root{color-scheme:light dark;--bg:#f5f7f8;--ink:#17242b;--dim:#5a6b74;--line:#cfd8dc;--card:#fff;
--fail:#c2410c;--pass:#9fb3bc}
@media(prefers-color-scheme:dark){:root{--bg:#10181c;--ink:#e4ecef;--dim:#93a5ae;--line:#2b3a42;
--card:#17222700;--fail:#fb7a3c;--pass:#48606c}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,sans-serif}
main{max-width:56rem;margin:auto;padding:3rem 1.25rem 4rem}
h1{font-size:2.2rem;line-height:1.15;margin:.2rem 0 1rem;text-wrap:balance}
h2{font-size:1.15rem;margin:2.5rem 0 .5rem}
code,pre,.id{font-family:ui-monospace,Consolas,monospace;font-size:.9rem;overflow-wrap:anywhere}
.id,.dim{color:var(--dim)}
.cause{border-top:3px solid var(--fail);background:var(--card);padding:1.25rem 0;margin-top:1.5rem}
.row{display:flex;flex-wrap:wrap;gap:.35rem 1rem;align-items:center;margin:.6rem 0}
.count{min-width:8.5rem;font-variant-numeric:tabular-nums;font-weight:600}
.runs{display:inline-flex;flex-wrap:wrap;gap:3px}
.runs i{width:18px;height:18px;border-radius:3px;background:var(--pass);font:700 13px/18px system-ui;
text-align:center;color:var(--bg)}
.runs i.f{background:var(--fail)}
pre{border:1px solid var(--line);border-radius:6px;padding:.8rem 1rem;white-space:pre-wrap;margin:.5rem 0}
.wrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:.92rem}
th,td{text-align:left;padding:.45rem .8rem .45rem 0;border-bottom:1px solid var(--line);vertical-align:top}
"""


def _runs(trial):
    cells = "".join('<i class="f">×</i>' if o.failed else "<i></i>" for o in trial.outcomes)
    label = f"{trial.fails} of {trial.n} runs failed"
    return f'<span class="runs" role="img" aria-label="{label}">{cells}</span>'


def _row(trial):
    return (f'<div class="row"><span class="count">{trial.fails} of {trial.n} failed</span>'
            f'{_runs(trial)}<span>{escape(trial.condition.describe())}</span></div>')


def html(d):
    title = d.causes[0].title if d.causes else VERDICTS[d.verdict]
    parts = [f'<div class="id">{escape(d.nodeid)}</div><h1>{escape(title)}</h1>']
    if not d.causes:
        parts.append(_row(d.baseline))
    for i, cause in enumerate(d.causes):
        error = next(o for o in cause.failing.outcomes if o.failed)
        parts.append('<section class="cause">')
        if i:
            parts.append(f"<h2>Also: {escape(cause.title)}</h2>")
        parts += [_row(cause.failing), _row(cause.passing)]
        if _ci_note(cause):
            parts.append(f"<p>{_ci_note(cause)}</p>")
        parts += [f"<p>{escape(ADVICE[cause.axis])}</p>", "<h2>Reproduce it</h2>",
                  f"<pre>{escape(command(d.nodeid, cause.failing.condition))}</pre>",
                  "<h2>Error</h2>",
                  f"<pre>{escape(f'{error.type}: {error.message}')}</pre></section>"]
    if d.explanation:
        parts.append("<h2>In plain words</h2>"
                     f"<p>{escape(d.explanation)}</p><p class='dim'>Written by AI from "
                     "the results on this page.</p>")
    if d.ci:
        parts.append("<h2>The CI failure</h2><p>"
                     f'<a href="{escape(d.ci.get("url") or "", quote=True)}">'
                     f'{escape(d.ci.get("job") or "job")}</a> failed at '
                     f'{escape(d.ci.get("failed_at") or "an unknown time")}. It '
                     f'{escape(d.ci.get("evidence") or "passed on re-run")}.</p>'
                     f"<pre>{escape(d.ci.get('message') or 'no message in the log')}</pre>")
    parts.append("<h2>Every condition tried</h2><div class='wrap'><table><tr><th>Condition<th>Phase"
                 "<th>Failed</tr>")
    for t in d.trials:
        parts.append(f"<tr><td>{escape(t.condition.describe())}<td>{t.phase}<td>{t.fails}/{t.n}</tr>")
    parts.append("</table></div>")
    parts += [f"<p class='dim'>Skipped {escape(s)}</p>" for s in d.skipped]
    if d.out_of_budget:
        parts.append("<p>Stopped at the time budget before trying everything.</p>")
    parts.append(f"<p class='dim'>{d.runs} runs in {d.seconds:.0f} seconds, by Shakedown.</p>")
    return ("<!DOCTYPE html><html lang='en'><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>Shakedown: {escape(title)}</title><style>{CSS}</style>"
            f"<main>{''.join(parts)}</main></html>")
