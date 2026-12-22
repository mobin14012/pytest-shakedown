"""Optional plain-English summary from a local Ollama model.

The model only rewords a finished diagnosis. It never decides the cause.
"""
import json
import urllib.error
import urllib.request

from .engine import ADVICE
from .runner import ShakedownError


def explain(diagnosis, model, host="http://localhost:11434"):
    if not diagnosis.causes:
        return None
    cause = diagnosis.causes[0]
    error = next(o for o in cause.failing.outcomes if o.failed)
    prompt = (
        "Explain this flaky-test diagnosis to the test's author in at most 4 sentences. "
        "Use only these facts; do not invent code or numbers.\n"
        f"Test: {diagnosis.nodeid}\nCause: {cause.title}\n"
        f"Failed {cause.failing.fails}/{cause.failing.n} runs: {cause.failing.condition.describe()}\n"
        f"Failed {cause.passing.fails}/{cause.passing.n} runs: {cause.passing.condition.describe()}\n"
        f"Error: {error.type}: {error.message}\nUsual fix: {ADVICE[cause.axis]}\n"
    )
    request = urllib.request.Request(
        host + "/api/generate",
        json.dumps({"model": model, "prompt": prompt, "stream": False}).encode(),
        {"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=180) as response:
            return json.load(response)["response"].strip()
    except (OSError, urllib.error.URLError, KeyError, ValueError) as exc:
        raise ShakedownError(f"no explanation from Ollama ({exc}). Is `ollama serve` running, "
                             f"and is the model {model!r} pulled?") from exc
