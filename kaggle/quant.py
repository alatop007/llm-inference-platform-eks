#!/usr/bin/env python3
"""Week 6 on a Kaggle T4: Qwen2.5-3B in fp16, AWQ, GPTQ and FP8.

Each variant is served, answers the 30 quality prompts one at a time at temperature 0,
then gets `vllm bench serve` at concurrency 1 (20 prompts) and 16 (200 prompts).
fp16 runs twice: the rerun only answers the prompts, and its differences from the first
fp16 run are the quality noise floor. Output lands in /kaggle/working.
"""
import base64
import csv
import json
import os
import pathlib
import re
import signal
import subprocess
import sys
import time
import urllib.request

VLLM = "0.35.0"
OUT = pathlib.Path(os.environ.get("QUANT_OUT", "/kaggle/working"))
VENV = pathlib.Path("/tmp/venv")
PORT = 8000
URL = f"http://127.0.0.1:{PORT}"

SERVE = ["--dtype", "half", "--max-model-len", "4096"]
VARIANTS = [
    ("fp16", "Qwen/Qwen2.5-3B-Instruct"),
    ("fp16-rerun", "Qwen/Qwen2.5-3B-Instruct"),
    ("awq", "Qwen/Qwen2.5-3B-Instruct-AWQ"),
    ("gptq", "Qwen/Qwen2.5-3B-Instruct-GPTQ-Int4"),
    ("fp8", "RedHatAI/Qwen2.5-3B-Instruct-FP8-dynamic"),
]
LOADS = [(1, 20), (16, 200)]
BENCH = [
    "--dataset-name", "random", "--random-input-len", "512", "--random-output-len", "256",
    "--percentile-metrics", "ttft,tpot,itl,e2el", "--metric-percentiles", "50,95",
]

# scripts/kaggle-run.sh swaps this for the file's base64. Run locally, the file is read.
PROMPTS_B64 = "__EMBED_B64:benchmarks/quality/prompts.jsonl__"

LOG_FIELDS = {
    "load_gib": r"Model loading took ([\d.]+) GiB",
    "kv_tokens": r"GPU KV cache size: ([\d,]+) tokens",
    "max_conc_4k": r"Maximum concurrency for [\d,]+ tokens per request: ([\d.]+)x",
    "attn_backend": r"\]\s+attention\s+\|\s*\d+\s*\|\s*([^|]+?)\s*\|",
}
COLUMNS = [
    "variant", "model", "status", "ready_s", *LOG_FIELDS, "linear_kernel", "linear_rows",
    "prompts_answered", "prompts_hit_cap",
    "c1_tok_s", "c1_tpot_p50_ms",
    "c16_tok_s", "c16_ttft_p50_ms", "c16_ttft_p95_ms", "c16_tpot_p50_ms", "c16_itl_p95_ms",
]


def prompts():
    if PROMPTS_B64.startswith("__EMBED"):
        path = pathlib.Path(__file__).resolve().parent.parent / PROMPTS_B64.split(":", 1)[1][:-2]
        text = path.read_text()
    else:
        text = base64.b64decode(PROMPTS_B64).decode()
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def parse_log(text):
    row = {}
    for name, pat in LOG_FIELDS.items():
        m = re.search(pat, text)
        row[name] = m.group(1).replace(",", "") if m else ""
    # "linear | 144 | MarlinLinearKernel | modules": the biggest row is the kernel that matters
    rows = [(int(c), b.strip()) for c, b in
            re.findall(r"\]\s+linear\s+\|\s*(\d+)\s*\|\s*([^|]+?)\s*\|", text)]
    row["linear_kernel"] = max(rows)[1] if rows else ""
    row["linear_rows"] = "; ".join(f"{b} x{c}" for c, b in rows)
    return row


def capture(cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def card():
    return capture(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader"])


def gpu_used_mib():
    out = capture(["nvidia-smi", "--id=0", "--query-gpu=memory.used",
                   "--format=csv,noheader,nounits"])
    return int(out.splitlines()[0]) if out else 0


def guard():
    """vLLM 0.35.0 needs compute capability 7.5. Kaggle has handed out P100s (6.0)."""
    got = card()
    print("card:", got or "none", flush=True)
    if "T4" not in got:
        (OUT / "provenance.txt").write_text(f"WRONG CARD: {got or 'no gpu'}\n")
        sys.exit(f"need a T4, got {got or 'no gpu'}. nothing was run.")
    return got.splitlines()[0]


def sh(cmd):
    print("+", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, check=True)


def install():
    t = time.time()
    sh([sys.executable, "-m", "pip", "install", "-q", "uv"])
    sh(["uv", "venv", str(VENV), "--python", sys.executable])
    sh(["uv", "pip", "install", "-q", "--python", str(VENV / "bin" / "python"), f"vllm=={VLLM}"])
    print(f"install took {time.time() - t:.0f}s", flush=True)


def provenance(got):
    pkgs = capture(["uv", "pip", "freeze", "--python", str(VENV / "bin" / "python")])
    keep = [l for l in pkgs.splitlines() if re.match(r"(vllm|torch|triton|transformers)==", l)]
    (OUT / "provenance.txt").write_text("\n".join([
        time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        f"card: {got}", f"python: {sys.version.split()[0]}", *keep,
        "serve flags: " + " ".join(SERVE), "",
        capture(["nvidia-smi"]),
    ]) + "\n")


def serve(name, model):
    log = open(OUT / f"{name}.log", "w")
    proc = subprocess.Popen(
        [str(VENV / "bin" / "vllm"), "serve", model, *SERVE, "--port", str(PORT)],
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
        env={**os.environ, "CUDA_VISIBLE_DEVICES": "0"})
    t0 = time.time()
    while time.time() - t0 < 900:
        if proc.poll() is not None:
            return proc, None
        try:
            if urllib.request.urlopen(f"{URL}/health", timeout=3).status == 200:
                return proc, round(time.time() - t0)
        except Exception:
            pass
        time.sleep(5)
    return proc, None


def stop(proc):
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    for _ in range(30):
        if gpu_used_mib() < 600:
            return
        time.sleep(2)
    print("warning: GPU memory not released", flush=True)


def ask(model, prompt):
    body = json.dumps({"model": model, "temperature": 0, "max_tokens": 256,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request(f"{URL}/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json"})
    return json.load(urllib.request.urlopen(req, timeout=300))


def run_prompts(name, model, rows):
    """One at a time, so batching cannot change the answers."""
    answered = capped = 0
    with open(OUT / f"quality-{name}.jsonl", "w") as f:
        for r in rows:
            out = ask(model, r["prompt"])
            choice = out["choices"][0]
            capped += choice.get("finish_reason") == "length"
            answered += 1
            f.write(json.dumps({"id": r["id"], "kind": r["kind"],
                                "output": choice["message"]["content"],
                                "finish": choice.get("finish_reason"),
                                "tokens": out.get("usage", {}).get("completion_tokens")}) + "\n")
    return answered, capped


def bench(name, model, conc, n):
    fn = f"{name}-c{conc}.json"
    rc = subprocess.run([str(VENV / "bin" / "vllm"), "bench", "serve", "--model", model,
                         "--port", str(PORT), *BENCH, "--num-prompts", str(n),
                         "--max-concurrency", str(conc), "--save-result",
                         "--result-dir", str(OUT), "--result-filename", fn]).returncode
    path = OUT / fn
    return json.loads(path.read_text()) if rc == 0 and path.exists() else None


def one_variant(name, model, rows):
    print(f"\n=== {name}: {model}", flush=True)
    row = {"variant": name, "model": model}
    proc, ready = serve(name, model)
    row["ready_s"] = ready if ready is not None else ""
    failed = []
    try:
        if ready is None:
            failed.append("serve")
        else:
            try:
                row["prompts_answered"], row["prompts_hit_cap"] = run_prompts(name, model, rows)
            except Exception as e:
                print(f"prompts failed: {e}", flush=True)
                failed.append("prompts")
            if name != "fp16-rerun":
                for conc, n in LOADS:
                    j = bench(name, model, conc, n)
                    if j is None:
                        failed.append(f"c{conc}")
                        continue
                    row[f"c{conc}_tok_s"] = round(j["output_throughput"], 2)
                    row[f"c{conc}_tpot_p50_ms"] = round(j["p50_tpot_ms"], 2)
                    if conc == 16:
                        row["c16_ttft_p50_ms"] = round(j["p50_ttft_ms"], 2)
                        row["c16_ttft_p95_ms"] = round(j["p95_ttft_ms"], 2)
                        row["c16_itl_p95_ms"] = round(j["p95_itl_ms"], 2)
    finally:
        stop(proc)
    row["status"] = "ok" if not failed else "failed: " + ",".join(failed)
    row.update(parse_log((OUT / f"{name}.log").read_text(errors="replace")))
    print({k: row.get(k, "") for k in ("variant", "status", "load_gib", "kv_tokens",
                                       "linear_kernel", "c1_tok_s", "c16_tok_s")}, flush=True)
    return row


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rows = prompts()
    got = guard()
    (OUT / "prompts.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    install()
    provenance(got)
    results = [one_variant(name, model, rows) for name, model in VARIANTS]
    with open(OUT / "wk6-runs.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)
    print("\nRESULTS")
    print((OUT / "wk6-runs.csv").read_text())
    if not any(r["status"] == "ok" for r in results):
        sys.exit("no variant completed")


if __name__ == "__main__":
    main()
