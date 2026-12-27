import argparse
import json
import math
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path


def require_t4(name):
    if not name or not re.search(r"\bT4\b", name.splitlines()[0]):
        raise ValueError("GPU 0 must be a T4; stop this session")


def card():
    return subprocess.check_output(["nvidia-smi", "--id=0",
        "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"], text=True).strip()


def validate(row, n):
    expected = dict(num_prompts=n, completed=n, failed=0,
                    total_input_tokens=512*n, total_output_tokens=256*n)
    for key, value in expected.items():
        if row.get(key) != value:
            raise ValueError(f"{key}: expected {value}, got {row.get(key)}")
    if row.get("input_lens") != [512]*n or row.get("output_lens") != [256]*n:
        raise ValueError("Unexpected per-request lengths")
    if len(row.get("errors", [])) != n or any(row["errors"]):
        raise ValueError("Missing or failed per-request results")
    keys = [f"p{p}_{m}_ms" for m in ("ttft", "itl", "tpot", "e2el") for p in (50, 95)]
    for key in [*keys, "duration", "output_throughput"]:
        v = row.get(key)
        if type(v) not in (float, int) or not math.isfinite(v) or v <= 0:
            raise ValueError(f"Missing or invalid {key}")
    if len(row.get("ttfts", [])) != n or len(row.get("itls", [])) != n:
        raise ValueError("Missing detailed timing rows")
    for ttft, gaps in zip(row["ttfts"], row["itls"]):
        if not gaps or not all(math.isfinite(t) and t >= 0 for t in [ttft, *gaps]):
            raise ValueError("Missing or invalid first-event or gap timing")


def seed_for(out, cap):
    # New prompts per run and cap. A repeated prompt is answered from the prefix cache.
    return zlib.crc32(f"{out.name}/c{cap}".encode())


def parse_counters(text):
    totals = []
    for name in ("queries", "hits"):
        found = re.findall(rf"^vllm:prefix_cache_{name}_total(?:{{.*}})? (\S+)$", text, re.M)
        if not found:
            raise ValueError(f"No prefix cache {name} counter in /metrics")
        totals.append(int(sum(map(float, found))))
    return tuple(totals)


def cache_counters(url):
    with urllib.request.urlopen(url + "/metrics", timeout=30) as response:
        return parse_counters(response.read().decode())


def measure(prefix, out, concurrencies, num_prompts, alias="chat", url=None):
    if url:
        (out / "cache.csv").write_text("cap,seed,prompt_tokens,cached_tokens\n")
    for cap in concurrencies:
        path = out / f"{alias}-c{cap}.json"
        if path.exists():
            raise FileExistsError(path)
        seed = seed_for(out, cap)
        cmd = [*prefix, "--dataset-name", "random", "--seed", str(seed),
               "--random-input-len", "512", "--random-output-len", "256", "--ignore-eos",
               "--num-warmups", "3", "--num-prompts", str(num_prompts),
               "--max-concurrency", str(cap), "--percentile-metrics", "ttft,itl,tpot,e2el",
               "--metric-percentiles", "50,95", "--save-result", "--save-detailed",
               "--result-dir", str(out), "--result-filename", path.name]
        before = cache_counters(url) if url else None
        print("Starting", path.name, flush=True)
        with path.with_suffix(".log").open("x") as log:
            print(json.dumps(cmd), file=log, flush=True)
            subprocess.run(cmd, check=True, stdout=log, stderr=subprocess.STDOUT, timeout=1800)
        row = json.loads(path.read_text())
        if row.get("max_concurrency") != cap:
            raise ValueError(f"{path}: wrong concurrency")
        validate(row, num_prompts)
        if url:
            asked, cached = (b - a for a, b in zip(before, cache_counters(url)))
            with (out / "cache.csv").open("a") as f:
                f.write(f"{cap},{seed},{asked},{cached}\n")
            if asked < 512*num_prompts or cached > 0.05*asked:
                raise ValueError(f"c{cap}: {cached} of {asked} prompt tokens came from the cache")
        met = row["p95_ttft_ms"] < 1500 and row["p95_itl_ms"] < 60
        print(cap, "p95 TTFT/ITL ms:", row["p95_ttft_ms"], row["p95_itl_ms"],
              "output tok/s:", row["output_throughput"], "both below target:", met, flush=True)


def check_port(port):
    with socket.socket() as sock:
        # Without this, the last server's closed connections block the port for 60 s.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))


def ready(url, proc, alias):
    deadline = time.monotonic() + (900 if proc else 30)
    while time.monotonic() < deadline:
        if proc and proc.poll() is not None:
            raise RuntimeError("Server exited; inspect server.log")
        try:
            with urllib.request.urlopen(url + "/health", timeout=3) as response:
                if response.status == 200:
                    break
        except (urllib.error.URLError, TimeoutError) as exc:
            print("Waiting for /health:", type(exc).__name__, flush=True)
        time.sleep(5)
    else:
        raise TimeoutError("Readiness deadline exceeded")
    body = {"model": alias, "temperature": 0, "max_tokens": 16,
            "messages": [{"role": "user", "content": "What is 2 + 2? Reply only with the digit."}]}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=90) as response:
        answer = json.load(response)
    if answer["model"] != alias or answer["choices"][0]["message"]["content"].strip() != "4":
        raise ValueError("Wrong model or known-answer check failed; inspect before timing")
    print("Known-answer check passed:", alias, flush=True)


def run(args):
    local = args.mode in ("t4", "mx450")
    small = args.mode == "mx450"
    if not re.fullmatch("[0-9a-f]{40}", args.revision):
        raise ValueError("Pass the reviewed full commit, not a branch")
    if small and args.revision != "7ae557604adf67be50417f59c2c2f167def9a775":
        raise ValueError("Use the Week 6 small revision for MX450")
    os.environ.update(CUDA_VISIBLE_DEVICES="0", VLLM_NO_USAGE_STATS="1", HF_HUB_DISABLE_TELEMETRY="1")
    os.environ.pop("OPENAI_API_KEY", None)
    gpu = card() if local else "remote; attach node evidence separately"
    if args.mode == "t4":
        require_t4(gpu)
    if local:
        import torch
        if torch.cuda.device_count() != 1:
            raise RuntimeError("Expected one visible GPU")
        if not small:
            require_t4(torch.cuda.get_device_name(0))
        elif "MX450" not in torch.cuda.get_device_name(0):
            raise ValueError("This rehearsal profile is for the MX450")
    packages = {p: version(p) for p in ("vllm", "torch", "transformers", "huggingface-hub")}
    if packages["vllm"] != "0.35.0":
        raise ValueError("Use the pinned environment")
    from huggingface_hub import snapshot_download
    repo = "Qwen/Qwen2.5-0.5B-Instruct" if small else "Qwen/Qwen2.5-1.5B-Instruct"
    model = snapshot_download(repo, revision=args.revision)
    if Path(model).name != args.revision:
        raise ValueError("Resolved snapshot does not match the reviewed commit")
    os.environ["HF_HUB_OFFLINE"] = "1"
    binary = str(Path(sys.executable).with_name("vllm"))
    alias = "small" if small else "chat"
    port = {"direct": 18001, "gateway": 18080}.get(args.mode, 8000)
    url = f"http://127.0.0.1:{port}"
    engine = [binary, "serve", model, "--served-model-name", alias, "--dtype", "half",
              "--host", "127.0.0.1", "--port", str(port), "--shutdown-timeout", "90",
              "--max-model-len", "2048" if small else "4096"]
    if small:
        engine.extend(["--enforce-eager", "--max-num-seqs", "16", "--max-num-batched-tokens",
                       "1024", "--kv-cache-memory-bytes", "350000000"])
    load = [binary, "bench", "serve", "--backend", "openai", "--model", model,
            "--tokenizer", model, "--served-model-name", alias, "--base-url", url,
            "--endpoint", "/v1/completions"]
    caps, n = ([1], 2) if small else (args.caps, 100)
    info = dict(utc=datetime.now(timezone.utc).isoformat(), mode=args.mode, card=gpu,
                packages=packages, python=sys.version, repo=repo, revision=args.revision,
                serve=engine if local else None, load=load, caps=caps, prompts_per_cap=n)
    (args.out / "run.json").write_text(json.dumps(info, indent=2))
    proc = None
    try:
        if local:
            check_port(port)
            with (args.out / "server.log").open("x") as log:
                proc = subprocess.Popen(engine, stdout=log, stderr=subprocess.STDOUT)
        ready(url, proc, alias)
        # The gateway has its own /metrics, so its runs rely on the seeds alone.
        measure(load, args.out, caps, n, alias, None if args.mode == "gateway" else url)
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=115)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("mode", choices=("mx450", "t4", "direct", "gateway"))
    cli.add_argument("revision")
    cli.add_argument("out", type=Path)
    cli.add_argument("--caps", type=int, nargs="+", choices=(1, 4, 8, 16), default=[1, 4, 8, 16])
    args = cli.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    try:
        run(args)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        (args.out / "failure.txt").write_text(f"{type(exc).__name__}: {exc}\n")
        raise
    print("All requested rows validated:", args.out)
