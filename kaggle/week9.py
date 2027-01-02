#!/usr/bin/env python3
"""Week 9 on Kaggle's two T4s: what the prefix cache saves, and what routing to it saves.

cache: one GPU, prefix caching off and on. Every call starts with the same long system prompt.
route: one vLLM per GPU behind the llm-d router. Random picks, its default policy, and inflight: the
       default with the router counting its own open calls instead of reading vLLM's queue.
pile:  the same three when everyone shares one prompt and vLLM has no cap on requests.
cache and route run twice, the second time in reverse order. Output lands in /kaggle/working.
"""
import csv
import hashlib
import http.client
import io
import json
import math
import os
import pathlib
import random
import re
import signal
import statistics
import subprocess
import sys
import tarfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

VLLM = "0.35.0"
MODEL, REVISION = "Qwen/Qwen2.5-1.5B-Instruct", "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
OUT = pathlib.Path(os.environ.get("WK9_OUT", "/kaggle/working"))
WORK = pathlib.Path("/tmp/week9")
VENV = WORK / "venv"
ENVOY = ("https://github.com/envoyproxy/envoy/releases/download/v1.40.2/envoy-1.40.2-linux-x86_64",
         "1d64506e25c1844f146162ddb2ece7010fa4e784faddb40a079021491f1f03cc")
# llm-d-router v1.1.0, linux/amd64
EPP_IMAGE = ("llm-d/llm-d-router-endpoint-picker",
             "sha256:9eba174d55ef115993769dfe969ed06306ace7f32f727d507431d706c09915ec")
PORTS = (8001, 8002)
ROUTER = 18080

PREFIX_WORDS = 2000
CACHE_LOADS = ((1, 40), (8, 80))  # at once, calls
CAP = 8  # calls per GPU, from docs/slo.md
SESSIONS, TURNS, AT_ONCE = 64, 4, 2 * CAP
PILE_CALLS = 161
POLICIES = ("random", "default", "inflight")
WORDS = ("account order refund parcel invoice window garden letter market river number summer table "
         "school doctor engine ticket travel winter yellow bridge corner dinner family ground").split()


def words(seed, n):
    return " ".join(random.Random(seed).choices(WORDS, k=n))


def p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1]


def sh(cmd):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, check=True)


def guard():
    got = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
                         capture_output=True, text=True).stdout.strip().splitlines()
    print("cards:", got or "none", flush=True)
    if len(got) != 2 or not all("T4" in c for c in got):
        sys.exit(f"need two T4s, got {got or 'no gpu'}. nothing was run.")
    return got


def fetch(url, sha=None, headers=None):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=300) as r:
        data = r.read()
    if sha and hashlib.sha256(data).hexdigest() != sha:
        raise ValueError(f"checksum mismatch: {url}")
    return data


def fetch_router(folder):
    """Envoy from its release page, and the endpoint picker out of its image. Kaggle has no docker."""
    (folder / "envoy").write_bytes(fetch(*ENVOY))
    repo, digest = EPP_IMAGE
    token = json.loads(fetch(f"https://ghcr.io/token?scope=repository:{repo}:pull"))["token"]
    auth = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.oci.image.manifest.v1+json"}
    base = f"https://ghcr.io/v2/{repo}"
    layers = json.loads(fetch(f"{base}/manifests/{digest}", digest[7:], auth))["layers"]
    big = max(layers, key=lambda layer: layer["size"])["digest"]
    with tarfile.open(fileobj=io.BytesIO(fetch(f"{base}/blobs/{big}", big[7:], auth))) as tar:
        name = next(m for m in tar.getnames() if m.endswith("app/epp"))
        (folder / "epp").write_bytes(tar.extractfile(name).read())
    for name in ("envoy", "epp"):
        (folder / name).chmod(0o755)


def install(cards):
    sh([sys.executable, "-m", "pip", "install", "-q", "uv"])
    sh(["uv", "venv", VENV, "--python", sys.executable])
    python = VENV / "bin" / "python"
    sh(["uv", "pip", "install", "-q", "--python", python, f"vllm=={VLLM}"])
    fetch_router(WORK)
    pkgs = subprocess.run(["uv", "pip", "freeze", "--python", python], capture_output=True, text=True).stdout
    (OUT / "provenance.txt").write_text("\n".join([
        time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()), *cards, f"{MODEL}@{REVISION}",
        *re.findall(r"^(?:vllm|torch|transformers)==.*$", pkgs, re.M), ENVOY[0], "@".join(EPP_IMAGE)]) + "\n")


def engine(gpu, caching, cap=CAP):
    """Command and environment for one vLLM."""
    return ([VENV / "bin" / "vllm", "serve", MODEL, "--revision", REVISION, "--served-model-name", "chat",
             "--dtype", "half", "--max-model-len", "4096", "--host", "127.0.0.1", "--port", str(PORTS[gpu]),
             "--enable-prefix-caching" if caching else "--no-enable-prefix-caching",
             *(["--max-num-seqs", str(cap)] if cap else [])],
            {"CUDA_VISIBLE_DEVICES": str(gpu), "VLLM_NO_USAGE_STATS": "1"})


def start(name, cmd, env=None):
    with open(OUT / f"{name}.log", "w") as log:
        return subprocess.Popen(list(map(str, cmd)), stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True, env={**os.environ, **(env or {})})


def stop(*procs):
    for p in procs:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGTERM)
    for p in procs:
        try:
            p.wait(60)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


def until_ready(port, *procs, seconds=900):
    """Ready means it answers a question, not that the port is open."""
    end = time.time() + seconds
    while time.time() < end:
        for p in procs:
            if p.poll() is not None:
                raise RuntimeError(f"port {port}: {pathlib.Path(p.args[0]).name} exited with {p.returncode}, see its log")
        ok = call(port, [{"role": "user", "content": "Say hello."}], 4)["result"] == "ok"
        if ok and all(p.poll() is None for p in procs):  # not some other server on this port
            return
        time.sleep(2)
    raise TimeoutError(f"port {port} not ready after {seconds} s")


def call(port, messages, tokens):
    """One streamed answer. TTFT is the time to the first text, not to the headers."""
    row = dict(result="cut off", ttft_ms=None, prompt_tokens=None, server="", text="", start=round(time.time(), 3))
    body = json.dumps(dict(model="chat", messages=messages, max_tokens=tokens, temperature=0, ignore_eos=True,
                           stream=True, stream_options={"include_usage": True}))
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
    began = time.perf_counter()
    try:
        con.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
        r = con.getresponse()
        if r.status != 200:
            row["result"] = f"HTTP {r.status}"
            return row
        row["server"] = r.headers.get("x-served-by", "")
        for line in r:
            if not line.startswith(b"data:"):
                continue
            if line[5:].strip() == b"[DONE]":
                row["result"] = "ok" if row["text"] else "empty"
                continue
            event = json.loads(line[5:])
            if event.get("usage"):
                row["prompt_tokens"] = event["usage"]["prompt_tokens"]
            for choice in event.get("choices", []):
                if text := (choice.get("delta") or {}).get("content"):
                    if row["ttft_ms"] is None:
                        row["ttft_ms"] = round(1000 * (time.perf_counter() - began), 1)
                    row["text"] += text
    except (OSError, http.client.HTTPException) as exc:
        if row["ttft_ms"] is None:
            row["result"] = f"failed: {type(exc).__name__}"
    finally:
        con.close()
        row["end"] = round(time.time(), 3)
    return row


def counters(port):
    """Prompt tokens looked up in the prefix cache, and tokens found. None when vLLM doesn't say."""
    try:
        text = fetch(f"http://127.0.0.1:{port}/metrics").decode()
    except OSError:
        return [None, None]
    found = [re.findall(rf"^vllm:prefix_cache_{name}_total(?:{{.*}})? (\S+)$", text, re.M) for name in ("queries", "hits")]
    return [sum(map(number, f)) if f else None for f in found]


def number(text):
    try:
        return float(text)
    except ValueError:
        return math.nan


def plain(reading):
    """JSON has no NaN or infinity, so those are saved as text."""
    return [v if v is None or math.isfinite(v) else str(v) for v in reading]


def cached(before, after, caching=True):
    """Percent of prompt tokens read from the cache. Blank, with the reason, when nothing was measured."""
    if not caching:
        return "", "off"
    pairs = [(b, a) for old, new in zip(before, after) for b, a in zip(old, new)]
    if any(None in pair for pair in pairs):
        return "", "missing"
    readings = [*before, *after]
    if not all(0 <= v < math.inf for reading in readings for v in reading) or any(hit > asked for asked, hit in readings):
        return "", "invalid"
    if any(a < b for b, a in pairs):  # the engine restarted
        return "", "reset"
    if any(a[1] - b[1] > a[0] - b[0] for b, a in zip(before, after)):  # per engine, a total would hide it
        return "", "invalid"
    asked, hit = (sum(a[i] - b[i] for a, b in zip(after, before)) for i in (0, 1))
    return (round(100 * hit / asked, 1), "measured") if asked else ("", "nothing looked up")


def summary(rows, before, after, caching=True):
    """first: the prompt is new to every server. repeat: some server has seen it. all: what users get."""
    ok = [r for r in rows if r["result"] == "ok"]
    first = [r["ttft_ms"] for r in ok if r["turn"] == 0]
    repeat = [r["ttft_ms"] for r in ok if r["turn"] > 0]
    every = [r["ttft_ms"] for r in ok]
    share, why = cached(before, after, caching)
    served = [sum(r["server"].endswith(f":{p}") for r in ok) for p in PORTS]
    return dict(calls=len(rows), failed=len(rows) - len(ok), prompt_tokens=round(statistics.median(r["prompt_tokens"] for r in ok)),
                first_p50_ms=round(statistics.median(first), 1) if first else "", repeat_p50_ms=round(statistics.median(repeat), 1),
                repeat_p95_ms=p95(repeat), all_p50_ms=round(statistics.median(every), 1), all_p95_ms=p95(every), cached_pct=share, cache=why,
                per_gpu="/".join(map(str, served)) if any(served) else "")


def measure(arm, ports, work, caching=True):
    before = [counters(p) for p in ports]
    began = time.time()
    rows = work()
    ended = time.time()
    after = [counters(p) for p in ports]
    seconds = round(ended - began, 1)
    with open(OUT / f"calls-{arm}.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps({k: v for k, v in r.items() if k != "text"}) + "\n")
    engines = {p: dict(before=plain(b), after=plain(a)) for p, b, a in zip(ports, before, after)}
    (OUT / f"counters-{arm}.json").write_text(json.dumps(
        dict(began=round(began, 3), ended=round(ended, 3), seconds=seconds, caching=caching, engines=engines), allow_nan=False) + "\n")
    row = dict(arm=arm, **summary(rows, before, after, caching), seconds=seconds)
    print(row, flush=True)
    return row


def shared_prompt(port, name, at_once, n, tokens=16, new=True):
    """A chatbot: one long system prompt, a new question every time. If it is new, one call goes ahead."""
    system = {"role": "system", "content": f"Notes for {name}. " + words("shared", PREFIX_WORDS)}

    def one(i):
        question = f"Question {at_once}-{i}: {words(f'q{at_once}-{i}', 20)}?"
        return dict(call(port, [system, {"role": "user", "content": question}], tokens), turn=int(i > 0 or not new))

    rows = [one(0)]
    with ThreadPoolExecutor(at_once) as pool:
        return rows + list(pool.map(one, range(1, n)))


def cache_runs():
    for n, caching in enumerate((False, True, True, False), 1):
        name = f"{'on' if caching else 'off'}-{n}"
        proc = start(f"cache-{name}", *engine(0, caching))
        try:
            until_ready(PORTS[0], proc)
            for i, (at_once, calls) in enumerate(CACHE_LOADS):
                yield measure(f"cache-{name}-c{at_once}", PORTS[:1],
                              lambda: shared_prompt(PORTS[0], "everyone", at_once, calls, new=i == 0), caching)
        finally:
            stop(proc)


def conversations(arm):
    """Each session has a long document of its own and sends its whole history every turn."""
    def session(s):
        rows = []
        messages = [{"role": "system", "content": f"Run {arm}, customer {s}. " + words(s, PREFIX_WORDS)}]
        for turn in range(TURNS):
            messages.append({"role": "user", "content": f"Turn {turn}: {words(f'{s}-{turn}', 20)}?"})
            rows.append(dict(call(ROUTER, messages, 64), session=s, turn=turn))
            messages.append({"role": "assistant", "content": rows[-1]["text"]})
        return rows

    with ThreadPoolExecutor(AT_ONCE) as pool:
        return [row for rows in pool.map(session, range(SESSIONS)) for row in rows]


def picker_config(policy):
    """default is what the llm-d chart installs: short queue, free cache, then known prefix."""
    use = [{"pluginRef": "random-picker"}] if policy == "random" else [
        {"pluginRef": "active-request-scorer" if policy == "inflight" else "queue-scorer", "weight": 2},
        {"pluginRef": "kv-cache-utilization-scorer", "weight": 2}, {"pluginRef": "prefix-cache-scorer", "weight": 3}]
    plugins = [{"type": u["pluginRef"]} for u in use]
    return dict(apiVersion="llm-d.ai/v1", kind="EndpointPickerConfig",
                plugins=[dict(name="servers", type="file-discovery", parameters={"path": str(WORK / "servers.yaml")}), *plugins],
                schedulingProfiles=[dict(name="default", plugins=use)],
                dataLayer={"discovery": {"endpoints": {"pluginRef": "servers"}}})


def envoy_config():
    """From the router's docs/discovery.md. Envoy asks the picker, then goes to the address it names."""
    ext = "type.googleapis.com/envoy.extensions."
    address = lambda port: {"socket_address": {"address": "127.0.0.1", "port_value": port}}
    manager = {
        "@type": ext + "filters.network.http_connection_manager.v3.HttpConnectionManager", "stat_prefix": "router",
        "route_config": {"virtual_hosts": [{
            "name": "all", "domains": ["*"],
            "response_headers_to_add": [{"header": {"key": "x-served-by", "value": "%UPSTREAM_REMOTE_ADDRESS%"}}],
            "routes": [{"match": {"prefix": "/"}, "route": {"cluster": "picked", "timeout": "600s"}}]}]},
        "http_filters": [
            {"name": "envoy.filters.http.ext_proc", "typed_config": {
                "@type": ext + "filters.http.ext_proc.v3.ExternalProcessor",
                "grpc_service": {"envoy_grpc": {"cluster_name": "epp", "authority": "localhost:9002"}, "timeout": "10s"},
                "processing_mode": {"request_header_mode": "SEND", "response_header_mode": "SEND",
                                    "request_body_mode": "FULL_DUPLEX_STREAMED", "response_body_mode": "FULL_DUPLEX_STREAMED",
                                    "request_trailer_mode": "SEND", "response_trailer_mode": "SEND"},
                "message_timeout": "600s"}},
            {"name": "envoy.filters.http.router", "typed_config": {"@type": ext + "filters.http.router.v3.Router"}}]}
    return {"static_resources": {
        "listeners": [{"name": "router", "address": address(ROUTER), "filter_chains": [{"filters": [
            {"name": "envoy.filters.network.http_connection_manager", "typed_config": manager}]}]}],
        "clusters": [
            {"name": "epp", "type": "STATIC", "connect_timeout": "5s",
             "typed_extension_protocol_options": {"envoy.extensions.upstreams.http.v3.HttpProtocolOptions": {
                 "@type": ext + "upstreams.http.v3.HttpProtocolOptions", "explicit_http_config": {"http2_protocol_options": {}}}},
             "load_assignment": {"cluster_name": "epp", "endpoints": [{"lb_endpoints": [{"endpoint": {"address": address(9002)}}]}]}},
            {"name": "picked", "type": "ORIGINAL_DST", "connect_timeout": "10s", "lb_policy": "CLUSTER_PROVIDED",
             "original_dst_lb_config": {"use_http_header": True, "http_header_name": "x-gateway-destination-endpoint"}}]}}


def routed(cap, arms):
    """Both engines behind the router, then one load per arm. A new picker each time, so it remembers nothing."""
    servers = [dict(name=f"gpu-{i}", address="127.0.0.1", port=str(p)) for i, p in enumerate(PORTS)]
    (WORK / "servers.yaml").write_text(json.dumps({"endpoints": servers}))
    (WORK / "envoy.yaml").write_text(json.dumps(envoy_config()))
    engines = [start(f"gpu{i}-cap-{cap or 'none'}", *engine(i, True, cap)) for i in range(len(PORTS))]
    envoy = None
    try:
        for port, proc in zip(PORTS, engines):
            until_ready(port, proc)
        envoy = start(f"envoy-cap-{cap or 'none'}", [WORK / "envoy", "-c", WORK / "envoy.yaml", "--log-level", "warn"])
        for arm, policy, load in arms:
            (OUT / f"{arm}.json").write_text(json.dumps(picker_config(policy), indent=1))
            epp = start(f"{arm}-picker", [WORK / "epp", "--config-file", OUT / f"{arm}.json", "--secure-serving=false",
                                          "--tracing=false", "--metrics-port", "9091"])
            try:
                until_ready(ROUTER, epp, envoy, seconds=60)
                time.sleep(2)
                yield measure(arm, PORTS, lambda: load(arm))
            finally:
                stop(epp)
    finally:
        stop(*engines, *([envoy] if envoy else []))


def one_prompt(arm):
    return shared_prompt(ROUTER, arm, AT_ONCE, PILE_CALLS, 64)


def route_runs():
    yield from routed(CAP, [
        *((f"route-{p}-{n}", p, conversations) for n, p in enumerate((*POLICIES, *POLICIES[::-1]), 1)),
        *((f"pile-{p}-cap", p, one_prompt) for p in POLICIES)])


def pile_runs():
    yield from routed(None, [(f"pile-{p}-nocap", p, one_prompt) for p in POLICIES])


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    cards = guard()
    install(cards)
    results, failed = [], False
    for runs in (cache_runs, route_runs, pile_runs):
        try:
            for row in runs():
                results.append(row)
        except Exception as exc:  # the other comparisons are still worth having
            failed = True
            print(f"{runs.__name__} stopped: {type(exc).__name__}: {exc}", flush=True)
    if results:
        with open(OUT / "wk9-runs.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=results[0].keys())
            w.writeheader()
            w.writerows(results)
        print("\nRESULTS\n" + (OUT / "wk9-runs.csv").read_text())
    if failed or any(r["failed"] for r in results):
        sys.exit("something failed: see the lines above")


if __name__ == "__main__":
    main()
