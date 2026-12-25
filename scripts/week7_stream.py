import argparse
import json
import os
import subprocess
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path


def stamp():
    return {"utc": datetime.now(timezone.utc).isoformat(), "s": time.monotonic()}


def overlap(first, delete_sent, delete_ack, last_content, done, hook_seconds):
    return first < delete_sent <= delete_ack and delete_ack + hook_seconds < last_content <= done


def save(path, record):
    with path.open("x") as f:
        json.dump(record, f, indent=2)
    print(path.name, json.dumps(record), flush=True)


def read_stream(lines, model, on_first=None):
    count, finish = 0, None
    first = last = None
    for raw in lines:
        if not raw.startswith(b"data:"):
            continue
        data = raw[5:].strip()
        if data == b"[DONE]":
            if not count or finish not in ("stop", "length"):
                raise ValueError("Missing content or successful finish")
            return dict(first=first, last=last, done=stamp(), finish=finish, events=count)
        event = json.loads(data)
        if "error" in event or event.get("model") != model:
            raise ValueError("Upstream error or wrong model")
        for choice in event["choices"]:
            text = (choice.get("delta") or {}).get("content")
            if text:
                if finish is not None or not isinstance(text, str):
                    raise ValueError("Invalid content sequence")
                last = stamp()
                count += 1
                if count == 1:
                    first = last
                    if on_first:
                        on_first(first)
            if choice.get("finish_reason") is not None:
                finish = choice["finish_reason"]
    raise ValueError("EOF without [DONE]")


def send(folder, cap, model, fixed):
    rid = uuid.uuid4().hex
    body = {"model": model, "stream": True, "temperature": 0, "max_tokens": cap,
            "messages": [{"role": "user", "content": "List 1 to 2000, one number per line."}]}
    if fixed:
        body["ignore_eos"] = True
    req = urllib.request.Request("http://127.0.0.1:18080/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "X-Request-ID": rid})
    record = dict(id=rid, context=os.environ["W7_CTX"], model=model, cap=cap, fixed=fixed, start=stamp())
    save(folder / "start.json", record)
    with urllib.request.urlopen(req, timeout=180) as response:
        if (response.status != 200 or response.headers.get_content_type() != "text/event-stream"
                or response.headers.get("X-Request-ID") != rid):
            raise ValueError("Wrong status, media type or gateway request ID")
        receipt = read_stream(response, model,
            lambda t: save(folder / "first.json", dict(record, first=t)))
    save(folder / "result.json", dict(record, http=200, **receipt))


def confirm_target(pods, slices, name, uid):
    ready = [ep["targetRef"] for s in slices for ep in s.get("endpoints", [])
             if ep["conditions"].get("ready") is True and not ep["conditions"].get("terminating")]
    if len(pods) != 1 or len(ready) != 1:
        raise ValueError("Need one pod and one Ready endpoint; do not guess")
    for obj in (pods[0]["metadata"], ready[0]):
        if (obj["name"], obj["uid"]) != (name, uid) or obj.get("deletionTimestamp"):
            raise ValueError("Serving pod identity changed")


def delete(folder, pod, uid):
    first = json.loads((folder / "first.json").read_text())
    context = os.environ["W7_CTX"]
    if context not in ("kind-llm-w7", "week7-eks") or first["context"] != context:
        raise ValueError("Unexpected context")
    model = first["model"]
    if model not in ("small", "chat") or not pod.startswith(f"vllm-{model}-"):
        raise ValueError("Wrong release")
    k = ["kubectl", "--context", context, "-n", "week7"]
    def items(resource, label):
        return json.loads(subprocess.check_output(
            k + ["get", resource, "-l", f"{label}=vllm-{model}", "-o", "json"]))["items"]
    confirm_target(items("pods", "app.kubernetes.io/instance"),
                   items("endpointslices", "kubernetes.io/service-name"), pod, uid)
    if (folder / "result.json").exists() or not 0 <= time.monotonic() - first["first"]["s"] < 90:
        raise ValueError("Already finished or stale attempt")
    with (folder / "delete.json").open("x") as f:
        sent = stamp()
        subprocess.run(k + ["delete", "pod", pod, "--wait=false"], check=True)
        ack = stamp()
        record = dict(id=first["id"], pod=pod, uid=uid, sent=sent, ack=ack)
        json.dump(record, f, indent=2)
        print(json.dumps(record))


def check(folder):
    r = json.loads((folder / "result.json").read_text())
    d = json.loads((folder / "delete.json").read_text())
    if d["id"] != r["id"] or not overlap(r["first"]["s"], d["sent"]["s"],
            d["ack"]["s"], r["last"]["s"], r["done"]["s"], 10):
        raise ValueError("No proven overlap beyond the hook")
    print("Timing only OK. Check old UID, shutdown log, endpoint change and dashboard.")


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    ops = cli.add_subparsers(dest="op", required=True)
    for name in ("send", "delete", "check"):
        op = ops.add_parser(name)
        op.add_argument("folder", type=Path)
        if name == "send":
            op.add_argument("cap", type=int)
            op.add_argument("--model", choices=("small", "chat"), default="small")
            op.add_argument("--fixed", action="store_true")
        elif name == "delete":
            op.add_argument("pod")
            op.add_argument("uid")
    args = cli.parse_args()
    if args.op == "send":
        send(args.folder, args.cap, args.model, args.fixed)
    elif args.op == "delete":
        delete(args.folder, args.pod, args.uid)
    else:
        check(args.folder)
