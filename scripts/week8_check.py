"""Did the run prove what it was meant to? Exits 0 yes, 1 no, 2 can't tell yet.

first LOG POD...   the first whole answer from each pod
loss  LOG --began T --ended T --leaving POD --staying POD
                   what a disruption lost, from week8_load.py's log. Times are `date +%s`
spike DIR PROMPTS  week8-spike.sh's result and recording
"""
import argparse
import csv
import json
import math
import time
from datetime import datetime, timezone
from pathlib import Path


def read(path):
    """The calls by id. A call nobody saw the end of has no result."""
    calls = {}
    for line in Path(path).read_text().splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # the last line, still being written. Its call then counts as open
        if row["event"] == "start":
            calls[row["id"]] = dict(id=row["id"], start=row["at"], end=None, result=None, pod="")
        else:
            calls[row["id"]].update(end=row["at"], result=row["result"], pod=row["pod"])
    return list(calls.values())


def first(calls, pods):
    code, lines = 0, []
    for pod in pods:
        done = [c for c in calls if c["pod"] == pod and c["result"] == "ok"]
        if done:
            c = min(done, key=lambda c: c["end"])
            lines.append(f"{pod} {datetime.fromtimestamp(c['end'], timezone.utc):%H:%M:%S} "
                         f"first whole answer, {c['end'] - c['start']:.0f} s after it was sent, call {c['id']}")
        else:
            code = 2
            lines.append(f"{pod} has finished no answer")
    return code, lines


def loss(calls, began, ended, leaving, staying):
    window = [c for c in calls if c["start"] < ended and (c["end"] is None or c["end"] > began)]
    lost = [c for c in window if c["result"] not in ("ok", "cancelled", None)]
    if lost:
        return 1, [f"LOST {len(lost)} of {len(window)} calls",
                   *(f"  {c['result']}, sent {c['start'] - began:+.0f} s, ended {c['end'] - began:+.0f} s, call {c['id']}" for c in lost)]
    unended = sum(c["result"] is None for c in window)
    cancelled = sum(c["result"] == "cancelled" for c in window)
    ok = [c for c in window if c["result"] == "ok"]
    on_it = sum(c["pod"] == leaving and c["start"] < began for c in ok)
    fresh = sum(c["pod"] == staying and c["start"] > began for c in ok)
    gaps = [why for bad, why in (
        (not window, "no calls in the window"),
        (unended, f"{unended} without an ending"),
        (cancelled, f"{cancelled} cancelled by the load generator"),
        (window and not on_it, f"no call was open on {leaving} when it began"),
        (window and not fresh, f"{staying} answered no new call")) if bad]
    if gaps:
        return 2, ["INCONCLUSIVE", *(f"  {g}" for g in gaps)]
    return 0, [f"PASS: {len(window)} calls, all finished. {on_it} open on {leaving} when it began, "
               f"{fresh} new ones answered by {staying}"]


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
            readings = sum(r["waiting"] != "" for r in csv.DictReader(f))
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
    two.add_argument("--began", type=float, required=True)
    two.add_argument("--ended", type=float, required=True)
    two.add_argument("--leaving", required=True)
    two.add_argument("--staying", required=True)
    for sub in (one, two):
        sub.add_argument("--wait", type=int, default=0, help="seconds to keep looking while it can't tell")
    three = does.add_parser("spike")
    three.add_argument("folder", type=Path)
    three.add_argument("prompts", type=int)
    a = cli.parse_args()
    deadline = time.monotonic() + getattr(a, "wait", 0)
    while True:
        if a.what == "spike":
            code, lines = spike(a.folder, a.prompts)
        elif a.what == "first":
            code, lines = first(read(a.log), a.pods)
        else:
            code, lines = loss(read(a.log), a.began, a.ended, a.leaving, a.staying)
        if code != 2 or time.monotonic() >= deadline:
            break
        time.sleep(2)
    print("\n".join(lines))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
