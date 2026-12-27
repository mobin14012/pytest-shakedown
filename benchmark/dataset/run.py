"""Scores Shakedown on real flaky tests whose cause was established by researchers.

    python benchmark/dataset/run.py --split test

Needs Docker. The data is by Gruber et al., "An Empirical Study of Flaky Tests in
Python" (ICST 2021), https://zenodo.org/records/4450435, CC BY 4.0:
- 100 flaky tests that do not depend on order, with causes classified by hand
- 4461 order-dependent tests, of which a fixed random sample is used, at most one per project

Projects are split by a hash of their name. Bugs were fixed using `dev` only.
"""
import argparse
import csv
import hashlib
import json
import random
import subprocess
import time
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
DATA = "https://zenodo.org/api/records/4450435/files/{}/content"
IMAGE = "shakedown-dataset"

# The study's category -> the axes that would be a correct answer.
CORRECT = {
    "order": {"order"}, "network": {"network"}, "random": {"rng"}, "time": {"clock", "tz"},
    "unordered collection": {"hash"}, "concurrency": {"threads", "io", "copies", "pauses"},
    "async wait": {"threads", "io", "copies", "pauses"}, "IO": {"copies"},
    "resource leak": set(), "Test Case Timeout": set(),
}


def rows(name, folder):
    path = folder / name
    if not path.exists():
        folder.mkdir(parents=True, exist_ok=True)
        urllib.request.urlretrieve(DATA.format(name), path)
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def to_case(row, cause):
    module = row["Test_filename"].removesuffix(".py").replace("/", ".")
    classes = row["Test_classname"].removeprefix(module).strip(".")
    parts = [row["Test_filename"], *filter(None, classes.split(".")),
             row["Test_funcname"] + row["Test_parametrization"]]
    return {"project": row["Project_Name"], "url": row["Project_URL"], "commit": row["Project_Hash"],
            "test": "::".join(parts), "cause": cause}


def load(folder, order_sample):
    cases = [to_case(r, r["flakiness category"]) for r in rows("NOD_manual_classification.csv", folder)]
    by_project = {}
    for row in rows("victims_brittles.csv", folder):
        by_project.setdefault(row["Project_Name"], []).append(row)
    rng = random.Random(2021)
    for name in rng.sample(sorted(by_project), order_sample):
        cases.append(to_case(rng.choice(by_project[name]), "order"))
    for case in cases:
        digest = hashlib.sha256(case["project"].encode()).digest()[0]
        case["split"] = "dev" if digest < 77 else "test"  # about 30% dev
    return cases


def run(case, budget, folder):
    for _ in range(3):
        result = attempt(case, budget, folder)
        if result["status"] != "offline":
            break
    return result


def attempt(case, budget, folder):
    key = hashlib.sha256((case["url"] + case["test"]).encode()).hexdigest()[:16]
    saved = folder / f"{key}.json"
    if saved.exists():
        return json.loads(saved.read_text(encoding="utf-8"))
    name = f"shakedown-{key}"
    cmd = ["docker", "run", "--rm", "--name", name, "--memory", "1g", "--cpus", "2",
           "--pids-limit", "512", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--dns", "1.1.1.1", "--dns", "8.8.8.8", "-e", "GIT_TERMINAL_PROMPT=0",
           "-v", "shakedown-uv-cache:/cache", IMAGE, json.dumps({**case, "budget": budget})]
    started = time.monotonic()
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=budget + 600)
        line = next((x for x in done.stdout.splitlines() if x.startswith("RESULT ")), None)
        result = json.loads(line[7:]) if line else {"status": "crashed", "detail": done.stderr[-400:]}
    except subprocess.TimeoutExpired:
        subprocess.run(["docker", "kill", name], capture_output=True)
        result = {"status": "crashed", "detail": "container timed out"}
    result = {**case, **result, "seconds": round(time.monotonic() - started)}
    if result["status"] != "offline":
        saved.write_text(json.dumps(result), encoding="utf-8")
    print(f"{grade(result):<14} {case['cause']:<12} {found(result) or '-':<8} {case['project']}", flush=True)
    return result


def found(result):
    causes = result.get("diagnosis", {}).get("causes")
    return causes[0]["axis"] if causes else None


def grade(result):
    if result["status"] != "diagnosed":
        return "not-runnable"
    axis = found(result)
    if axis:
        return "correct" if axis in CORRECT[result["cause"]] else "wrong"
    if result["diagnosis"]["verdict"] == "always-fails":
        return "broken-now"  # e.g. the website it needs is gone: no longer a flaky test
    return "dont-know"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", choices=["dev", "test"], default="test")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--budget", type=float, default=300)
    parser.add_argument("--order-sample", type=int, default=100)
    parser.add_argument("--axes", type=lambda value: value.split(","),
                        help="only these axes, e.g. to look for false alarms of a new one")
    parser.add_argument("--work", type=Path, default=Path.home() / ".cache" / "shakedown-dataset")
    parser.add_argument("--csv", type=Path)
    parser.add_argument("--minutes", type=float, help="start no new case after this; run again to resume")
    args = parser.parse_args()

    # Built from the tool's code as it is now: don't change it between resumed runs.
    subprocess.run(["docker", "build", "-q", "-t", IMAGE, "-f", str(HERE / "Dockerfile"),
                    str(HERE.parent.parent)], check=True)
    # Create the shared download cache up front: parallel first use of a volume can clash.
    subprocess.run(["docker", "run", "--rm", "--entrypoint", "true", "-v", "shakedown-uv-cache:/cache",
                    IMAGE], check=True)
    cases = [{**c, "axes": args.axes} for c in load(args.work, args.order_sample) if c["split"] == args.split]
    folder = args.work / "results" / args.split
    folder.mkdir(parents=True, exist_ok=True)
    stop = time.monotonic() + args.minutes * 60 if args.minutes else float("inf")
    with ThreadPoolExecutor(args.jobs) as pool:
        results = list(pool.map(
            lambda c: run(c, args.budget, folder) if time.monotonic() < stop else None, cases))
    if None in results:
        print(f"{results.count(None)} of {len(results)} cases left")
        return

    print(f"\n{'cause':<22}{'correct':>9}{'wrong':>9}{'dont-know':>11}{'broken-now':>12}{'not-runnable':>14}")
    grades = ["correct", "wrong", "dont-know", "broken-now", "not-runnable"]
    table = Counter((r["cause"], grade(r)) for r in results)
    for cause in [*sorted({r["cause"] for r in results}), "TOTAL"]:
        n = [sum(v for (c, g), v in table.items() if g == want and cause in (c, "TOTAL")) for want in grades]
        print(f"{cause:<22}{n[0]:>9}{n[1]:>9}{n[2]:>11}{n[3]:>12}{n[4]:>14}")
    if args.csv:
        with open(args.csv, "w", encoding="utf-8", newline="") as fh:
            out = csv.writer(fh, lineterminator="\n")
            out.writerow(["project", "url", "commit", "test", "cause", "found", "grade", "runs"])
            for r in results:
                out.writerow([r["project"], r["url"], r["commit"], r["test"], r["cause"], found(r) or "",
                              grade(r), r.get("diagnosis", {}).get("runs", "")])


if __name__ == "__main__":
    main()
