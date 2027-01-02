"""Did the run prove what it was meant to? Exits 0 yes, 1 no, 2 can't tell.

first LOG POD...   the first whole answer from each pod
loss  LOG --began T [--draining T] --drained T --recovered T --leaving POD --staying POD
                   what a disruption lost, from week8_load.py's log. Times are `date +%s.%3N`
spike DIR PROMPTS  week8-spike.sh's result and recording

--wait keeps looking while calls are open and the load generator is still running, even after a loss is found.
--save adds the verdict to a file. Use it instead of tee, which hides the exit code.
"""
import argparse
import csv
import fcntl
import json
import math
import re
import time
from datetime import datetime, timezone
from pathlib import Path

ENDINGS = ("ok", "cut off", "bad answer", "cancelled")
LOST = ("cut off", "bad answer", "refused")


def clock(at):
    return f"{datetime.fromtimestamp(at, timezone.utc):%H:%M:%S}"


def add(calls, line):
    """Takes one line in. Returns what is wrong with it."""
    try:
        row = json.loads(line)
    except ValueError:
        return "not JSON"
    rid, event, at = (row.get(k) for k in ("id", "event", "at")) if type(row) is dict else (None, None, None)
    if type(rid) is not str or not rid or event not in ("start", "end"):
        return "not a start or an end"
    if type(at) not in (int, float) or not 0 < at < time.time() + 1:
        return f"impossible time {at}"
    call = calls.get(rid)
    if event == "start":
        if call:
            return f"call {rid} started twice"
        calls[rid] = dict(id=rid, start=at, end=None, result=None, pod="")
        return None
    result, pod = row.get("result"), row.get("pod")
    if not call:
        return f"call {rid} never started"
    if type(result) is not str or type(pod) is not str or not (result in ENDINGS or result.startswith("refused ")):
        return f"call {rid} has an unknown ending"
    twice = call["result"] is not None
    if not twice or not call["result"].startswith(LOST):  # a second ending can't hide a loss
        call.update(end=at, result=result, pod=pod)
    if twice:
        return f"call {rid} ended twice"
    if at < call["start"] or row.get("started") != call["start"]:
        return f"call {rid} ended before it started, or started at two times"
    return None


def read(path):
    """The calls, what is wrong with the log, and whether its last line is unfinished."""
    *lines, rest = Path(path).read_bytes().split(b"\n")
    calls, wrong = {}, []
    for n, line in enumerate(lines, 1):
        if problem := add(calls, line):
            wrong.append(f"line {n}: {problem}")
    return list(calls.values()), wrong, bool(rest)


def being_written(path):
    """week8_load.py holds a lock on its log until it ends."""
    with open(path, "rb") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def first(calls, pods):
    code, lines = 0, []
    for pod in pods:
        done = [c for c in calls if c["pod"] == pod and c["result"] == "ok"]
        if done:
            c = min(done, key=lambda c: c["end"])
            lines.append(f"{pod} {clock(c['end'])} "
                         f"first whole answer, {c['end'] - c['start']:.0f} s after it was sent, call {c['id']}")
        else:
            code = 2
            lines.append(f"{pod} has finished no answer")
    return code, "FOUND", lines, 0


def loss(calls, began, draining, drained, recovered, leaving, staying):
    """Losses count from the disruption until two pods are ready again. The rest is about the drain itself."""
    window = [c for c in calls if c["start"] <= recovered and (c["end"] is None or c["end"] >= began)]
    ok = [c for c in window if c["result"] == "ok"]
    lost = [c for c in window if (c["result"] or "").startswith(LOST)]
    cancelled = sum(c["result"] == "cancelled" for c in window)
    unresolved = sum(c["result"] is None for c in window)
    counts = f"{len(window)} calls: {len(ok)} completed, {len(lost)} lost, {cancelled} cancelled, {unresolved} unresolved"
    if lost:
        more = [f"{unresolved} unresolved, so the loss may be higher"] if unresolved else []
        return 1, f"LOST {len(lost)} of {len(window)} calls", [counts, *more, *(
            f"{c['result']}, sent {c['start'] - began:+.1f} s, ended {c['end'] - began:+.1f} s, call {c['id']}" for c in lost)], unresolved
    on_it = sum(c["pod"] == leaving and c["start"] < draining < c["end"] for c in ok)
    fresh = sum(c["pod"] == staying and draining <= c["start"] < drained for c in ok)
    gaps = [why for bad, why in (
        (not window, "no calls in the window"),
        (window and not on_it, f"no call was open on {leaving} when it began to leave"),
        (window and not fresh, f"{staying} answered no call sent during the drain")) if bad]
    if gaps or unresolved or cancelled:
        return 2, "INCONCLUSIVE", [counts, *gaps], unresolved
    return 0, "PASS", [counts, f"{on_it} open on {leaving} when it began to leave, "
                               f"{fresh} sent during the drain and answered by {staying}"], 0


def moments(a):
    """The disruption's times, or why they can't be used. Whole seconds would miss a failure in the last one."""
    given = [a.began, a.draining or a.began, a.drained, a.recovered]
    if not all(re.fullmatch(r"\d+\.\d{3,}", t) for t in given):
        return None, f"times need milliseconds, as from date +%s.%3N. Got {given}"
    times = [float(t) for t in given]
    return (times, "") if times == sorted(times) else (None, f"times are out of order: {given}")


def judge(a):
    """Exit code, what to print, and whether looking again could change it."""
    def unusable(why):
        return 2, ["INCONCLUSIVE", f"  {why}"], False

    try:
        active = being_written(a.log)  # before reading, so nothing written in between is missed
        calls, wrong, unfinished = read(a.log)
    except OSError as exc:
        return unusable(f"no log: {exc}")
    if a.what == "first":
        code, verdict, lines, unresolved = first(calls, a.pods)
    else:
        if not a.leaving or not a.staying or a.leaving == a.staying:
            return unusable(f"need two different pods. Leaving is {a.leaving!r}, staying is {a.staying!r}")
        times, problem = moments(a)
        if problem:
            return unusable(problem)
        code, verdict, lines, unresolved = loss(calls, *times, a.leaving, a.staying)
    if wrong:
        lines += ["the log is broken" + ", so there may be more" * (code == 1), *wrong[:10]]
    if unfinished:
        lines.append("the log's last line is unfinished")
    if code == 0 and (wrong or unfinished):
        code = 2
    if code == 2:
        verdict = "INCONCLUSIVE"
    if (code == 2 or unresolved) and not active:
        lines.append("nothing is writing this log any more, so waiting won't help")
    again = unresolved or unfinished or (code == 2 and not wrong)
    return code, [verdict, *(f"  {line}" for line in lines)], active and again


def possible(text):
    try:
        return 0 <= float(text) < math.inf
    except ValueError:
        return False


def spike(folder, prompts):
    bad, row, readings = [], {}, 0
    try:
        row = json.loads((folder / "bench.json").read_text())
        for key, want in dict(num_prompts=prompts, completed=prompts, failed=0).items():
            if row.get(key) != want:
                bad.append(f"{key} is {row.get(key)}, not {want}")
        for key in ("duration", "output_throughput", "p50_ttft_ms", "p95_ttft_ms", "p50_itl_ms", "p95_itl_ms"):
            v = row.get(key)
            if type(v) not in (int, float) or not math.isfinite(v) or v <= 0:
                bad.append(f"{key} is {v}")
    except (OSError, ValueError, AttributeError) as exc:
        bad.append(f"no usable bench.json: {type(exc).__name__}")
    try:
        with open(folder / "timeline.csv", newline="") as f:
            for n, r in enumerate(csv.DictReader(f), 2):
                for key in ("waiting", "running"):
                    if r[key] != "" and not possible(r[key]):
                        bad.append(f"timeline.csv line {n}: {key} is {r[key]}, not a queue length")
                readings += r["waiting"] != ""
    except OSError:
        pass
    if not readings:
        bad.append("timeline.csv has no queue readings. Is Prometheus reachable, and scraping vLLM?")
    if bad:
        return 1, ["BAD RUN", *(f"  {b}" for b in bad)]
    return 0, [str({k: round(row[k]) for k in ("completed", "failed", "p95_ttft_ms", "p95_itl_ms", "output_throughput")})]


def main():
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    does = cli.add_subparsers(dest="what", required=True)
    one = does.add_parser("first")
    one.add_argument("log")
    one.add_argument("pods", nargs="+")
    two = does.add_parser("loss")
    two.add_argument("log")
    two.add_argument("--began", required=True, help="the delete, or when the Spot experiment was submitted")
    two.add_argument("--draining", help="when the pod began to leave, if that was later")
    two.add_argument("--drained", required=True, help="when that pod was gone")
    two.add_argument("--recovered", required=True, help="when two pods were ready again. In the Spot drill, when the replacement had answered a call")
    two.add_argument("--leaving", required=True)
    two.add_argument("--staying", required=True)
    for sub in (one, two):
        sub.add_argument("--wait", type=int, default=0, help="seconds to keep looking while calls are open")
        sub.add_argument("--save", type=Path, help="add the verdict to this file")
    three = does.add_parser("spike")
    three.add_argument("folder", type=Path)
    three.add_argument("prompts", type=int)
    a = cli.parse_args()
    if a.what == "spike":
        code, lines = spike(a.folder, a.prompts)
        print("\n".join(lines))
        raise SystemExit(code)
    with open(a.save or "/dev/null", "a") as saved:
        deadline = time.monotonic() + a.wait
        while True:
            code, lines, again = judge(a)
            if not again or time.monotonic() >= deadline:
                break
            time.sleep(1)
        print("\n".join(lines))
        print(f"{clock(time.time())} {a.what}, exit {code}", *lines, "", sep="\n", file=saved)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
