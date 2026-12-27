"""Record a scale-out: queue, replicas, pods and Karpenter nodes, every 2 s, into a CSV."""
import argparse
import csv
import json
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

POD = {"PodScheduled": "scheduled", "Initialized": "model fetched", "Ready": "ready"}
NODE = {"Launched": "launched", "Registered": "joined", "Initialized": "usable"}


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


class Log:
    """First time each step was reached. Kept here because a pod takes its history with it."""

    def __init__(self):
        self.steps, self.alive = {}, {}

    def add(self, when, what, detail=""):
        self.steps.setdefault(what, (when, what + detail))

    def note(self, when, what):
        """For things that can happen more than once."""
        self.steps[when, what] = when, what

    def see(self, kind, items, stages, now):
        names = {i["metadata"]["name"] for i in items}
        for name in self.alive.get(kind, set()) - names:
            self.add(now, f"{kind} {name} gone")
        self.alive[kind] = names
        for i in items:
            who = f"{kind} {i['metadata']['name']}"
            self.add(parse(i["metadata"]["creationTimestamp"]), f"{who} created")
            order = [*stages]
            for c in sorted(i.get("status", {}).get("conditions", []),
                            key=lambda c: order.index(c["type"]) if c["type"] in stages else len(order)):
                when = parse(c["lastTransitionTime"]) if c.get("lastTransitionTime") else now
                if c["type"] in stages and c["status"] == "True":
                    self.add(when, f"{who} {stages[c['type']]}")
                elif c["type"] == "PodScheduled" and c["status"] == "False":
                    self.add(when, f"{who} pending", ": " + c.get("message", "").split(". ")[0])

    def since(self, start):
        return sorted((step for step in self.steps.values() if step[0] >= start), key=lambda step: step[0])


def snapshot(items, release):
    by = {}
    for item in items:
        by.setdefault(item["kind"], []).append(item)
    deploy = next((d for d in by.get("Deployment", []) if d["metadata"]["name"] == release), None)
    hpa = next((h for h in by.get("HorizontalPodAutoscaler", [])
                if h["spec"]["scaleTargetRef"]["name"] == release), None)
    pods = [p for p in by.get("Pod", [])
            if p["metadata"].get("labels", {}).get("app.kubernetes.io/instance") == release]
    claims = by.get("NodeClaim", [])
    joined = [c for c in claims if any(s["type"] == "Registered" and s["status"] == "True"
                                       for s in c.get("status", {}).get("conditions", []))]
    return dict(wanted=hpa["status"].get("desiredReplicas", "") if hpa else "",
                replicas=deploy["spec"].get("replicas", 0) if deploy else 0,
                ready=deploy["status"].get("readyReplicas", 0) if deploy else 0,
                nodes=len(joined)), pods, claims


def prom(base, query):
    url = base + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
    with urllib.request.urlopen(url, timeout=5) as r:
        result = json.load(r)["data"]["result"]
    return float(result[0]["value"][1]) if result else ""


def main():
    cli = argparse.ArgumentParser()
    cli.add_argument("out")
    cli.add_argument("--context", required=True)
    cli.add_argument("--namespace", default="week7")
    cli.add_argument("--release", default="vllm-small")
    cli.add_argument("--seconds", type=int, default=120)
    cli.add_argument("--prometheus", default="http://127.0.0.1:9090")
    a = cli.parse_args()
    pick = f'{{namespace="{a.namespace}",service="{a.release}"}}'
    queries = dict(waiting=f"sum(vllm:num_requests_waiting{pick})", running=f"sum(vllm:num_requests_running{pick})",
                   kv=f"max(vllm:kv_cache_usage_perc{pick})")
    kubectl = ["kubectl", "--context", a.context]
    kinds = "deploy,hpa,pods"
    if subprocess.check_output([*kubectl, "api-resources", "--api-group=karpenter.sh", "-o", "name"]).strip():
        kinds += ",nodeclaims.karpenter.sh"
    start, last, log = time.monotonic(), {}, Log()
    begun = datetime.now(timezone.utc).replace(microsecond=0)
    with open(a.out, "x", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["utc", "seconds", *queries, "wanted", "replicas", "ready", "nodes"])
        while (t := time.monotonic() - start) < a.seconds:
            row = {k: prom(a.prometheus, q) for k, q in queries.items()}
            items = json.loads(subprocess.check_output(
                [*kubectl, "-n", a.namespace, "get", kinds, "-o", "json"]))["items"]
            state, pods, claims = snapshot(items, a.release)
            row |= state
            now = datetime.now(timezone.utc)
            w.writerow([now.strftime("%H:%M:%S"), round(t), *row.values()])
            f.flush()
            log.see("node", claims, NODE, now)
            log.see("pod", pods, POD, now)
            if last and bool(row["waiting"]) != bool(last["waiting"]):
                log.note(now, f"queue: {row['waiting'] or 0:.0f} waiting")
            if last and row["wanted"] != last["wanted"]:
                log.note(now, f"replicas wanted: {last['wanted']} to {row['wanted']}")
            if row != last:
                print(f"{t:4.0f}s", " ".join(f"{k}={v}" for k, v in row.items()), flush=True)
                last = row
            time.sleep(2)
    print()
    for when, what in log.since(begun):
        print(f"{when:%H:%M:%S} +{(when - begun).total_seconds():.0f}s {what}")


if __name__ == "__main__":
    main()
