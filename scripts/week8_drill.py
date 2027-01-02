"""Interrupt one GPU node for real, and only after a dry run. From the repo root, after `source scripts/week8-env.sh`:

preview   AWS picks a target and does nothing. It doesn't test the role's right to interrupt
live      sends the two-minute notice. It costs money and can't be taken back

live saves when it was sent and which pod leaves in $DAY/spot.env, for week8_check.py.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

MINUTES_LEFT = 20  # the drill and the teardown after it


def out(*cmd):
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"{' '.join(cmd[:3])} failed: {p.stderr.strip()}")
    return p.stdout.strip()


def kube(*args):
    return json.loads(out("kubectl", "--context", os.environ["W7_CTX"], "-n", "week7", "get", *args, "-o", "json"))["items"]


def account():
    if out("aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text") != os.environ["W7_ACCOUNT"]:
        sys.exit("wrong account")
    quota = float(out("aws", "service-quotas", "get-service-quota", "--service-code", "ec2", "--quota-code", "L-3819A6DF",
                      "--query", "Quota.Value", "--output", "text"))
    if quota < 12:
        sys.exit(f"GPU Spot quota is {quota:g}. The replacement needs 12, so skip the drill")


def eligible():
    """Instance to pod, for everything the drill could hit. Anything but two serving lab nodes stops it."""
    tagged = set(out("aws", "ec2", "describe-instances", "--filters", "Name=tag:SpotDrill,Values=llm-w7",
                     "Name=instance-state-name,Values=running", "--query", "Reservations[].Instances[].InstanceId",
                     "--output", "text").split())
    nodes = {n["spec"]["providerID"].rsplit("/", 1)[-1]: n["metadata"]["name"] for n in kube("nodes", "-l", "workload=gpu")}
    if set(nodes) != tagged:
        sys.exit(f"the tagged instances {sorted(tagged)} are not this cluster's GPU nodes {sorted(nodes)}")
    if len(nodes) != 2:
        sys.exit(f"need two GPU nodes, found {len(nodes)}")
    ready = {p["spec"].get("nodeName"): p["metadata"]["name"] for p in kube("pods", "-l", "app.kubernetes.io/instance=vllm-chat")
             if not p["metadata"].get("deletionTimestamp")
             and any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))}
    if set(ready) != set(nodes.values()):
        sys.exit("need one Ready chat pod on each GPU node")
    return {instance: ready[node] for instance, node in nodes.items()}


def start(*options):
    template = out("terraform", "-chdir=terraform", "output", "-raw", "spot_drill_template_id")
    return ["aws", "fis", "start-experiment", "--experiment-template-id", template, *options, "--query", "experiment.id", "--output", "text"]


def picked(experiment, allowed):
    """The one instance AWS resolved. Anything else comes back as the reason."""
    found = json.loads(out("aws", "fis", "list-experiment-resolved-targets", "--experiment-id", experiment))["resolvedTargets"]
    ids = set(re.findall(r"\bi-[0-9a-f]+\b", json.dumps(found)))
    if len(found) != 1 or len(ids) != 1:
        return None, f"AWS resolved {len(found)} targets, not 1"
    if not ids <= set(allowed):
        return None, f"AWS picked {ids}, not one of {sorted(allowed)}"
    return ids.pop(), ""


def preview(passed, wait, every):
    passed.unlink(missing_ok=True)
    account()
    nodes = eligible()
    experiment = out(*start("--experiment-options", "actionsMode=skip-all"))
    deadline = time.monotonic() + wait
    while True:
        e = json.loads(out("aws", "fis", "get-experiment", "--id", experiment, "--output", "json"))["experiment"]
        status = e["state"]["status"]
        if status in ("completed", "stopped", "failed", "cancelled"):
            break
        if time.monotonic() > deadline:
            sys.exit(f"still {status} after {wait} s. No pass, so no drill")
        time.sleep(every)
    mode = e.get("experimentOptions", {}).get("actionsMode")
    actions = {a["state"]["status"] for a in e.get("actions", {}).values()}
    if status != "completed" or mode != "skip-all" or actions != {"skipped"}:
        sys.exit(f"experiment {status}, mode {mode}, actions {sorted(actions)}. No pass, so no drill")
    target, why = picked(experiment, nodes)
    if not target:
        sys.exit(why)
    passed.write_text(json.dumps(sorted(nodes)))
    print(f"Dry run passed. AWS picked {nodes[target]}'s node. The real one picks again, from the same two")


def live(passed, wait, every):
    if not passed.exists():
        sys.exit("no dry run has passed: run preview first")
    stop = datetime.strptime(os.environ.get("W7_STOP_UTC") or sys.exit("W7_STOP_UTC is not set"), "%Y-%m-%dT%H:%MZ")
    left = (stop.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)).total_seconds() / 60
    if left < MINUTES_LEFT:
        sys.exit(f"{left:.0f} minutes to teardown. The drill needs {MINUTES_LEFT}, so skip it")
    account()
    eligible()
    try:
        typed = input(f"{left:.0f} minutes to teardown. This takes one GPU node away for good.\nType INTERRUPT llm-w7: ")
    except EOFError:
        typed = ""
    if typed != "INTERRUPT llm-w7":
        sys.exit("not approved, nothing sent")
    command = start()
    nodes = eligible()
    if sorted(nodes) != json.loads(passed.read_text()):
        sys.exit("the nodes changed since the dry run: run preview again")
    passed.unlink()
    began = time.time()
    experiment = out(*command)
    saved = Path(os.environ["DAY"], "spot.env")
    lines = [f"SPOT_BEGAN={began:.3f}", f"SPOT_EXPERIMENT={experiment}"]
    saved.write_text("\n".join(lines) + "\n")
    deadline = time.monotonic() + wait
    while True:
        target, why = picked(experiment, nodes)
        if target or time.monotonic() > deadline:
            break
        time.sleep(every)
    if not target:
        sys.exit(f"the notice was sent, but {why}. Look at the experiment")
    leaving = nodes[target]
    staying = next(pod for pod in nodes.values() if pod != leaving)
    saved.write_text("\n".join([*lines, f"LEAVING={leaving}", f"STAYING={staying}"]) + "\n")
    print(f"{datetime.fromtimestamp(began, timezone.utc):%H:%M:%S} notice sent. {leaving} leaves, {staying} stays")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cli.add_argument("action", choices=["preview", "live"])
    cli.add_argument("--wait", type=float, default=180)
    cli.add_argument("--every", type=float, default=5)
    a = cli.parse_args()
    dict(preview=preview, live=live)[a.action](Path(os.environ["DAY"], "spot-preview-passed"), a.wait, a.every)
