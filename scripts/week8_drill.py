"""Interrupt one GPU node for real, and only after a dry run. From the repo root, after `source scripts/week8-env.sh`:

preview   AWS picks a target and does nothing. It doesn't test the role's right to interrupt
live      submits the real experiment, once, then follows it. It costs money and can't be taken back
follow    watches the experiment that was submitted. It submits nothing, so run it again whenever live was cut short

Times and pod names go to $DAY/spot.env, for week8_check.py. Submitting is not the notice: that has arrived only when
Karpenter says so. And Ready is not serving: the replacement must write a whole answer to a call in $DAY/load.jsonl,
so week8_load.py has to be running. Exit 0: AWS says the interruption and the experiment both completed, the replacement
has answered, and both pods are still Ready. 1: it failed, or was never submitted. 2: unclear, so look and don't submit another.
"""
import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

import week8_check

MINUTES_LEFT = 20  # the drill and the teardown after it
LONGEST = 30  # seconds any one command may take
OVER = ("completed", "stopped", "failed", "cancelled")
NO_MORE = "Don't submit another experiment"


class Failed(Exception):
    pass


def now():
    return time.time()


def clock(at):
    return f"{datetime.fromtimestamp(at, timezone.utc):%H:%M:%S.%f}"[:-3]


def out(until, *cmd):
    """What the command prints. It gets until the deadline, and never more than LONGEST."""
    name = " ".join(cmd[:3])
    left = min(until - now(), LONGEST)
    if left <= 0:
        raise Failed(f"no time left for {name}")
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        answer, error = p.communicate(timeout=left)
    except BaseException as why:
        with suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        if isinstance(why, subprocess.TimeoutExpired):
            raise Failed(f"{name} did not answer in time") from None
        raise
    if p.returncode:
        raise Failed(f"{name} failed: {error.strip()}")
    return answer.strip()


def read(until, *cmd):
    try:
        return json.loads(out(until, *cmd))
    except ValueError:
        raise Failed(f"{' '.join(cmd[:3])} did not answer with JSON") from None


def kube(until, *args, namespace="week7"):
    return read(until, "kubectl", "--context", os.environ["W7_CTX"], "-n", namespace, "get", *args, "-o", "json")["items"]


def teardown(text):
    try:
        return datetime.strptime(text or "", "%Y-%m-%dT%H:%MZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        sys.exit("W7_STOP_UTC must hold the teardown time, like 2027-01-31T18:45Z")


def enough_time(stop):
    left = int((stop - now()) // 60)
    if left < MINUTES_LEFT:
        sys.exit(f"{left} minutes to teardown. The drill needs {MINUTES_LEFT}, so skip it. Nothing submitted")
    return left


def account(until):
    if out(until, "aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text") != os.environ["W7_ACCOUNT"]:
        sys.exit("wrong account")
    quota = float(out(until, "aws", "service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", "L-3819A6DF",
                      "--query", "Quota.Value", "--output", "text"))
    if not quota >= 12:
        sys.exit(f"GPU Spot quota is {quota:g}. The replacement needs 12, so skip the drill")


def chat_pods(until):
    """Name to (node, serving, leaving)"""
    return {p["metadata"]["name"]: (p["spec"].get("nodeName"),
                                    any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", [])),
                                    bool(p["metadata"].get("deletionTimestamp")))
            for p in kube(until, "pods", "-l", "app.kubernetes.io/instance=vllm-chat")}


def eligible(until):
    """Instance to (pod, node), for everything the drill could hit. Anything but two serving lab nodes stops it."""
    tagged = set(out(until, "aws", "ec2", "describe-instances", "--filters", "Name=tag:SpotDrill,Values=llm-w7",
                     "Name=instance-state-name,Values=running", "--query", "Reservations[].Instances[].InstanceId",
                     "--output", "text").split())
    nodes = {n["spec"]["providerID"].rsplit("/", 1)[-1]: n["metadata"]["name"] for n in kube(until, "nodes", "-l", "workload=gpu")}
    if set(nodes) != tagged:
        sys.exit(f"the tagged instances {sorted(tagged)} are not this cluster's GPU nodes {sorted(nodes)}")
    if len(nodes) != 2:
        sys.exit(f"need two GPU nodes, found {len(nodes)}")
    ready = {node: pod for pod, (node, serving, leaving) in chat_pods(until).items() if serving and not leaving}
    if set(ready) != set(nodes.values()):
        sys.exit("need one Ready chat pod on each GPU node")
    return {instance: (ready[node], node) for instance, node in nodes.items()}


def template(until):
    return out(until, "terraform", "-chdir=terraform", "output", "-raw", "spot_drill_template_id")


def start(until, template_id, *options):
    experiment = out(until, "aws", "fis", "start-experiment", "--experiment-template-id", template_id, *options,
                     "--query", "experiment.id", "--output", "text")
    if not experiment.startswith("EXP"):
        raise Failed("aws fis start-experiment gave no experiment ID")
    return experiment


def status_of(until, experiment):
    return read(until, "aws", "fis", "get-experiment", "--id", experiment, "--output", "json")["experiment"]


def targets_of(until, experiment):
    found = read(until, "aws", "fis", "list-experiment-resolved-targets", "--experiment-id", experiment, "--output", "json")
    return [(re.findall(r"\bi-[0-9a-f]+\b", json.dumps(t)) or ["unknown"])[0] for t in found["resolvedTargets"]]


def notices_of(until, _experiment):
    """Node and time of every Spot notice Karpenter got. It records them as events, to the second."""
    return [[e["involvedObject"]["name"], parse(e.get("eventTime") or e.get("firstTimestamp") or e["metadata"]["creationTimestamp"])]
            for e in kube(until, "events", "--field-selector", "reason=SpotInterrupted,involvedObject.kind=Node", namespace="default")]


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def notice_fits(spot):
    """The notice comes after the submission and before the drain it causes. If not, Karpenter's clock and this one disagree."""
    return float(spot["SPOT_SUBMITTED"]) <= float(spot["NOTICED"]) <= float(spot["DRAINING"])


def load_is_running(log):
    try:
        running = week8_check.being_written(log)
    except OSError:
        running = False
    if not running:
        sys.exit(f"no load is writing {log}, so nothing could show that the replacement answers. Nothing submitted")


def whole_answer(log, pod, since):
    """When the pod finished its first answer after that, and to which call. Raises what is missing."""
    try:
        calls, wrong, _ = week8_check.read(log)
    except OSError:
        raise Failed(f"{log.name}, which can't be read") from None
    if wrong:
        raise Failed(f"a {log.name} that can be trusted ({wrong[0]})")
    done = [(c["end"], c["id"]) for c in calls if c["pod"] == pod and c["result"] == "ok" and c["end"] >= since]
    if not done:
        raise Failed(f"a whole answer from {pod} in {log.name}")
    return min(done)


def unexpected(targets, nodes):
    if len(targets) != 1:
        return f"AWS resolved {len(targets)} targets, not 1"
    if targets[0] not in nodes:
        return f"AWS picked {targets[0]}, not one of {sorted(nodes)}"
    return ""


def load(saved):
    return dict(line.split("=", 1) for line in saved.read_text().split()) if saved.exists() else {}


def save(saved, spot):
    new = saved.with_suffix(".new")
    new.write_text("".join(f"{k}={v}\n" for k, v in spot.items()))
    new.replace(saved)


def nothing_submitted_yet(saved):
    if saved.exists():
        sys.exit(f"an experiment was already submitted, or may have been: {load(saved).get('SPOT_EXPERIMENT', 'no experiment ID')}. "
                 f"Run follow. {NO_MORE}")


def preview(saved, passed, wait, every):
    nothing_submitted_yet(saved)
    passed.unlink(missing_ok=True)
    stop = teardown(os.environ.get("W7_STOP_UTC"))
    enough_time(stop)
    until = min(now() + wait, stop - MINUTES_LEFT * 60)
    account(until)
    template_id, nodes = template(until), eligible(until)
    experiment = start(until, template_id, "--experiment-options", "actionsMode=skip-all")
    status = "pending"
    while status not in OVER:
        time.sleep(every)
        try:
            e = status_of(until, experiment)
        except Failed:
            if now() < until:
                raise
            sys.exit(f"{experiment} did not end in time: still {status}. No pass, so no drill")
        status = e["state"]["status"]
    mode = e.get("experimentOptions", {}).get("actionsMode")
    actions = {a["state"]["status"] for a in e.get("actions", {}).values()}
    if status != "completed" or mode != "skip-all" or actions != {"skipped"}:
        sys.exit(f"experiment {status}, mode {mode}, actions {sorted(actions)}. No pass, so no drill")
    targets = targets_of(until, experiment)
    if why := unexpected(targets, nodes):
        sys.exit(f"{why}. No pass, so no drill")
    if now() >= until:
        sys.exit("the dry run did not end in time. No pass, so no drill")
    passed.write_text(json.dumps(dict(template=template_id, nodes=sorted(nodes))))
    print(f"Dry run passed. AWS picked {nodes[targets[0]][0]}'s node. The real one picks again, from the same two")


def live(saved, passed, wait, every):
    nothing_submitted_yet(saved)
    if not passed.exists():
        sys.exit("no dry run has passed: run preview first")
    stop, log = teardown(os.environ.get("W7_STOP_UTC")), saved.with_name("load.jsonl")

    def as_previewed():
        template_id, nodes = template(stop), eligible(stop)
        if json.loads(passed.read_text()) != dict(template=template_id, nodes=sorted(nodes)):
            sys.exit("the template or the nodes changed since the dry run: run preview again")
        return template_id, nodes

    left = enough_time(stop)
    account(stop)
    as_previewed()
    load_is_running(log)
    try:
        typed = input(f"{left} minutes to teardown. This takes one GPU node away for good.\nType INTERRUPT llm-w7: ")
    except EOFError:
        typed = ""
    if typed != "INTERRUPT llm-w7":
        sys.exit("not approved, nothing submitted")
    enough_time(stop)
    template_id, nodes = as_previewed()
    load_is_running(log)
    account(stop)
    enough_time(stop)

    passed.unlink()
    submitted = now()
    spot = dict(SPOT_SUBMITTED=f"{submitted:.3f}", SPOT_TOKEN=f"llm-w7-{uuid.uuid4()}", SPOT_STOP_UTC=os.environ["W7_STOP_UTC"],
                SPOT_NODES=",".join(f"{instance}:{pod}:{node}" for instance, (pod, node) in nodes.items()))
    save(saved, spot)
    try:
        spot["SPOT_EXPERIMENT"] = start(now() + min(wait, LONGEST), template_id, "--client-token", spot["SPOT_TOKEN"])
    except Failed as why:
        print(f"{why}. The experiment may have been submitted. {NO_MORE}. Look for one from {clock(submitted)} or later:\n"
              f"aws fis list-experiments --experiment-template-id {template_id}")
        sys.exit(2)
    save(saved, spot)
    print(f"{clock(submitted)} experiment submitted: {spot['SPOT_EXPERIMENT']}", flush=True)
    follow(saved, passed, wait, every)


def follow(saved, _passed, wait, every):
    spot = load(saved)
    if not spot:
        sys.exit("no experiment was submitted: nothing to follow")
    experiment = spot.get("SPOT_EXPERIMENT")
    if not experiment:
        print(f"no experiment ID in {saved}. {NO_MORE}. Find it with aws fis list-experiments and add SPOT_EXPERIMENT=")
        sys.exit(2)
    until = min(now() + wait, teardown(spot["SPOT_STOP_UTC"]))
    submitted = float(spot["SPOT_SUBMITTED"])
    nodes = {instance: (pod, node) for instance, pod, node in (n.split(":") for n in spot["SPOT_NODES"].split(","))}
    raw = saved.parent / f"spot-{experiment}.json"
    evidence = json.loads(raw.read_text()) if raw.exists() else {}
    drains, over, present, looked = {}, False, None, None

    def ask():
        found = {}
        for key, question in dict(experiment=status_of, targets=targets_of, notices=notices_of).items():
            try:
                found[key] = question(until, experiment)
            except (Failed, LookupError):
                pass
        return found

    def note(key, at, text):
        if key not in spot:
            spot[key] = f"{at:.3f}"
            print(f"{clock(at)} {text}", flush=True)

    # AWS is asked on the side: its slow answers must not hide part of the drain.
    with ThreadPoolExecutor(1) as side:
        asking, asked = side.submit(ask), now()
        while True:
            before = now()
            try:
                present, fresh = chat_pods(until), True
                looked = now()
            except (Failed, LookupError):
                fresh = False  # present stays as it was last seen, for the message. It proves nothing any more
            for pod, (_, _, leaving) in (present or {}).items():
                if leaving and fresh:
                    # Seen leaving after the drain began, and before it ended: both times are inside the real drain.
                    first, _ = drains.get(pod, (looked, None))
                    drains[pod] = first, max(first, before)

            if asking.done():
                evidence.update(asking.result())
                if evidence:
                    raw.write_text(json.dumps(evidence, indent=1))
                state = evidence.get("experiment", {}).get("state", {})
                over = state.get("status") in OVER
                targets = evidence.get("targets", [])
                if targets and (why := unexpected(targets, nodes)):
                    sys.exit(f"{why}. Look at {experiment} and at what it hit, now. {NO_MORE}")
                if targets and "LEAVING" not in spot:
                    spot["LEAVING"] = nodes[targets[0]][0]
                    spot["STAYING"] = next(pod for instance, (pod, _) in nodes.items() if instance != targets[0])
                    print(f"{spot['LEAVING']} leaves, {spot['STAYING']} stays", flush=True)
                # The event has no fractions of a second.
                seen = [at for node, at in evidence.get("notices", []) if targets and node == nodes[targets[0]][1] and at >= int(submitted)]
                if seen:
                    note("NOTICED", max(min(seen), submitted), f"notice reached Karpenter for {nodes[targets[0]][1]}")
                actions = sorted({a["state"]["status"] for a in evidence.get("experiment", {}).get("actions", {}).values()})
                if over and (state["status"] != "completed" or actions != ["completed"]):
                    save(saved, spot)
                    sys.exit(f"{experiment} {state['status']}, interruption {actions}: {state.get('reason', 'no reason given')}. "
                             f"Investigate. {NO_MORE}")
                if now() >= asked + every and not (over and targets):
                    asking, asked = side.submit(ask), now()

            leaving, staying = spot.get("LEAVING"), spot.get("STAYING")
            if leaving in drains:
                first, last = drains[leaving]
                note("DRAINING", first, f"{leaving} draining")
                spot["DRAINED"] = f"{last:.3f}"
            gone = leaving and present is not None and leaving not in present
            serving = {pod for pod, (_, ready, going) in (present or {}).items() if ready and not going}
            if fresh and gone and staying in serving and (others := sorted(serving - {staying})):
                spot.setdefault("REPLACEMENT", others[0])
                note("RECOVERED", looked, f"two ready pods again: {staying} and {spot['REPLACEMENT']}")
            # The first recovery is only a time. Both pods must still be Ready when this ends.
            replacement, unproven = spot.get("REPLACEMENT"), ""
            if replacement and "ANSWERED" not in spot:
                try:
                    at, call = whole_answer(saved.with_name("load.jsonl"), replacement, float(spot["RECOVERED"]))
                    note("ANSWERED", at, f"first whole answer from {replacement}, call {call}")
                except Failed as missing:
                    unproven = str(missing)
            save(saved, spot)
            absent = [pod for pod in (staying, replacement) if pod not in serving] if replacement and present is not None else []

            waiting = [what for what, missing in {
                "AWS to name its target": not leaving,
                "the experiment to end": not over,
                f"{leaving} to leave": leaving and not gone,
                "two ready pods": not replacement,
                f"{' and '.join(absent)} to be ready": absent,
                unproven: unproven,
            }.items() if missing]
            if fresh and not waiting:
                break
            if now() + min(every, 0.5) >= until:
                print(f"{clock(now())} out of time, still waiting for {', '.join(waiting) or 'a fresh look at the pods'}. "
                      + (f"Pods last seen at {clock(looked)}. " if looked else "kubectl never answered. ")
                      + f"{experiment} is in {saved}. Investigate, and run follow to go on watching. {NO_MORE}")
                sys.exit(2)
            time.sleep(min(every, 0.5))

    if "DRAINING" not in spot:
        print(f"{experiment} completed, but nobody saw {leaving} drain, so its losses can't be checked. {NO_MORE}")
        sys.exit(2)
    at = {key: float(spot[key]) for key in ("SPOT_SUBMITTED", "DRAINING", "DRAINED", "RECOVERED", "ANSWERED")}
    if list(at.values()) != sorted(at.values()):
        print(f"{experiment} completed, but its times are out of order, so this clock was changed: {at}. Don't quote them. {NO_MORE}")
        sys.exit(2)
    if "NOTICED" not in spot:
        notice = "How long after the notice is unknown: nobody saw the notice arrive"
    elif notice_fits(spot):
        notice = f"Notice to recovery: about {at['RECOVERED'] - float(spot['NOTICED']):.0f} s"
    else:
        notice = "How long after the notice is unknown: the clocks disagree, Karpenter's puts it after the drain it caused"
        del spot["NOTICED"]  # the event itself stays in the experiment's file
        save(saved, spot)
    print(f"{experiment} completed, and so did its interruption. Submission to recovery: {at['RECOVERED'] - submitted:.0f} s, "
          f"to the replacement's first whole answer: {at['ANSWERED'] - submitted:.0f} s. {notice}")
    sys.exit(0)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("action", choices=["preview", "live", "follow"])
    cli.add_argument("--wait", type=float, help="seconds: 180 for preview, 900 for the rest. Teardown time always comes first")
    cli.add_argument("--every", type=float, default=5, help="seconds between two questions to AWS")
    a = cli.parse_args(argv)
    saved, passed = (Path(os.environ["DAY"], name) for name in ("spot.env", "spot-preview-passed"))
    try:
        globals()[a.action](saved, passed, a.wait or (180 if a.action == "preview" else 900), a.every)
    except Failed as why:
        sys.exit(f"{why}. Nothing interrupted")
    except KeyboardInterrupt:
        print("\nStopped watching." + (f" An experiment may be running: run follow. {NO_MORE}" if saved.exists() else " Nothing submitted"))
        sys.exit(2)


if __name__ == "__main__":
    main()
