"""Record a scale-out: queue, replicas and pod stages, every 2 s, into a CSV."""
import argparse
import csv
import json
import subprocess
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

STAGES = (("scheduled", "PodScheduled"), ("model fetched", "Initialized"), ("ready", "Ready"))


def parse(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def pod_stages(pod):
    """Seconds from pod creation to each stage it has reached."""
    born = parse(pod["metadata"]["creationTimestamp"])
    done = {c["type"]: c for c in pod["status"].get("conditions", []) if c["status"] == "True"}
    return {name: int((parse(done[kind]["lastTransitionTime"]) - born).total_seconds())
            for name, kind in STAGES if kind in done}


def why_pending(pod):
    for c in pod["status"].get("conditions", []):
        if c["type"] == "PodScheduled" and c["status"] == "False":
            return c.get("message", "").split(". ")[0]
    return ""


def snapshot(items, release):
    by = {}
    for item in items:
        by.setdefault(item["kind"], []).append(item)
    deploy = next((d for d in by.get("Deployment", []) if d["metadata"]["name"] == release), None)
    hpa = next((h for h in by.get("HorizontalPodAutoscaler", [])
                if h["spec"]["scaleTargetRef"]["name"] == release), None)
    pods = [p for p in by.get("Pod", [])
            if p["metadata"].get("labels", {}).get("app.kubernetes.io/instance") == release]
    return dict(wanted=hpa["status"].get("desiredReplicas", "") if hpa else "",
                replicas=deploy["spec"].get("replicas", 0) if deploy else 0,
                ready=deploy["status"].get("readyReplicas", 0) if deploy else 0), pods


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
    start, last, pods, reasons = time.monotonic(), None, [], {}
    with open(a.out, "x", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["utc", "seconds", *queries, "wanted", "replicas", "ready"])
        while (t := time.monotonic() - start) < a.seconds:
            now = {k: prom(a.prometheus, q) for k, q in queries.items()}
            items = json.loads(subprocess.check_output(
                ["kubectl", "--context", a.context, "-n", a.namespace, "get", "deploy,hpa,pods", "-o", "json"]))["items"]
            state, pods = snapshot(items, a.release)
            row = [*now.values(), *state.values()]
            w.writerow([datetime.now(timezone.utc).strftime("%H:%M:%S"), round(t), *row])
            f.flush()
            for p in pods:
                if why := why_pending(p):
                    reasons[p["metadata"]["name"]] = why
            if row != last:
                print(f"{t:4.0f}s", " ".join(f"{k}={v}" for k, v in {**now, **state}.items()), flush=True)
                last = row
            time.sleep(2)
    for p in pods:
        name = p["metadata"]["name"]
        print(name, "created", p["metadata"]["creationTimestamp"], pod_stages(p), reasons.get(name, ""))


if __name__ == "__main__":
    main()
