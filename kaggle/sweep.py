#!/usr/bin/env python3
"""Week 5 follow-up on a Kaggle T4: default cap, --enforce-eager, --max-num-seqs 16.

Runs as a Kaggle script kernel. Everything it keeps lands in /kaggle/working,
which is what `kaggle kernels output` downloads. The venv lives in /tmp so it
does not get shipped back.
"""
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

MODEL = "hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4"
VLLM = "0.35.0"
OUT = pathlib.Path(os.environ.get("SWEEP_OUT", "/kaggle/working"))
VENV = pathlib.Path("/tmp/venv")
PORT = 8000

# same flags as the first sweep (wk5/seqs-*.log), only the cap or graphs change
BASE = ["--dtype", "half", "--max-model-len", "8192", "--gpu-memory-utilization", "0.90"]
RUNS = {
    "default": [],
    "eager": ["--enforce-eager"],
    "seqs-16": ["--max-num-seqs", "16"],
}
BENCH = [
    "--dataset-name", "random", "--random-input-len", "256", "--random-output-len", "128",
    "--num-prompts", "128", "--max-concurrency", "128",
    "--percentile-metrics", "ttft,tpot,itl,e2el", "--metric-percentiles", "50,95",
]

LOG_FIELDS = {
    "kv_tokens": r"GPU KV cache size: ([\d,]+) tokens",
    "max_conc_8k": r"Maximum concurrency for [\d,]+ tokens per request: ([\d.]+)x",
    "kv_blocks": r"(\d+) KV cache blocks",
    "weights_gib": r"([\d.]+) GiB for consumed memory",
    "activation_gib": r"([\d.]+) GiB for peak activation",
    "graph_gib": r"([\d.]+) GiB for CUDAGraph memory",
    "graph_secs": r"Graph capturing finished in (\d+) secs",
    "suggested_kv_bytes": r"--kv-cache-memory=(\d+)",
}
BENCH_FIELDS = {
    "output_tok_s": "output_throughput",
    "total_tok_s": "total_token_throughput",
    "ttft_p50_ms": "p50_ttft_ms",
    "ttft_p95_ms": "p95_ttft_ms",
    "tpot_p50_ms": "p50_tpot_ms",
    "tpot_p95_ms": "p95_tpot_ms",
    "itl_p50_ms": "p50_itl_ms",
    "itl_p95_ms": "p95_itl_ms",
    "e2el_p95_ms": "p95_e2el_ms",
    "completed": "completed",
    "failed": "failed",
}
COLUMNS = ["run", "flags", "status", *LOG_FIELDS, "preemptions", *BENCH_FIELDS]


def parse_log(text):
    row = {}
    for name, pat in LOG_FIELDS.items():
        m = re.search(pat, text)
        row[name] = m.group(1).replace(",", "") if m else ""
    row["preemptions"] = len(re.findall(r"preempt", text, re.I))
    return row


def parse_bench(j):
    return {name: round(j[key], 2) if isinstance(j.get(key), float) else j.get(key, "")
            for name, key in BENCH_FIELDS.items()}


def sh(cmd, **kw):
    print("+", " ".join(map(str, cmd)), flush=True)
    return subprocess.run(cmd, check=True, **kw)


def capture(cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def card():
    return capture(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                    "--format=csv,noheader"])


def gpu_used_mib():
    out = capture(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"])
    return int(out.splitlines()[0]) if out else 0


def guard():
    """vLLM 0.35.0 needs compute capability 7.5. API-pushed kernels have drawn a P100 (6.0)."""
    got = card()
    print("card:", got or "none", flush=True)
    if "T4" not in got:
        (OUT / "provenance.txt").write_text(f"WRONG CARD: {got or 'no gpu'}\n")
        sys.exit(f"need a T4, got {got or 'no gpu'}. nothing was run.")
    return got


def provenance(got):
    py = str(VENV / "bin" / "python")
    pkgs = capture([py, "-m", "pip", "list", "--format=freeze"]) or capture(
        ["uv", "pip", "freeze", "--python", py])
    keep = [l for l in pkgs.splitlines() if re.match(r"(vllm|torch|triton|transformers|xformers)==", l)]
    (OUT / "provenance.txt").write_text("\n".join([
        time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        f"card: {got}",
        f"python: {sys.version.split()[0]}",
        f"model: {MODEL}",
        *keep, "",
        capture(["nvidia-smi"]),
    ]) + "\n")


def install():
    t = time.time()
    sh([sys.executable, "-m", "pip", "install", "-q", "uv"])
    sh(["uv", "venv", str(VENV), "--python", sys.executable])
    sh(["uv", "pip", "install", "-q", "--python", str(VENV / "bin" / "python"), f"vllm=={VLLM}"])
    print(f"install took {time.time() - t:.0f}s", flush=True)


def wait_ready(proc, limit=900):
    end = time.time() + limit
    while time.time() < end:
        if proc.poll() is not None:
            return False
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=3).status == 200:
                return True
        except Exception:
            pass
        time.sleep(5)
    return False


def stop(proc):
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
    for _ in range(30):
        if gpu_used_mib() < 600:
            return
        time.sleep(2)
    print("warning: GPU memory not released", flush=True)


def one_run(name, extra):
    vllm = str(VENV / "bin" / "vllm")
    log = OUT / f"{name}.log"
    flags = " ".join(BASE + extra)
    print(f"\n=== {name}: {flags}", flush=True)
    with open(log, "w") as f:
        proc = subprocess.Popen([vllm, "serve", MODEL, *BASE, *extra, "--port", str(PORT)],
                                stdout=f, stderr=subprocess.STDOUT, start_new_session=True)
        ok = wait_ready(proc)
        row = {"run": name, "flags": " ".join(extra) or "(defaults)"}
        if ok:
            bench = subprocess.run([vllm, "bench", "serve", "--model", MODEL, "--port", str(PORT),
                                    *BENCH, "--save-result", "--result-dir", str(OUT),
                                    "--result-filename", f"{name}.json"])
            ok = bench.returncode == 0
        row["status"] = "ok" if ok else "failed"
        stop(proc)
    row.update(parse_log(log.read_text(errors="replace")))
    jf = OUT / f"{name}.json"
    if ok and jf.exists():
        row.update(parse_bench(json.loads(jf.read_text())))
    print({k: row.get(k, "") for k in ("run", "status", "kv_tokens", "max_conc_8k",
                                      "activation_gib", "graph_gib", "output_tok_s")}, flush=True)
    return row


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    got = guard()
    install()
    provenance(got)
    rows = [one_run(name, extra) for name, extra in RUNS.items()]
    with open(OUT / "wk5b-runs.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    print("\nRESULTS")
    print((OUT / "wk5b-runs.csv").read_text())
    if not any(r["status"] == "ok" for r in rows):
        sys.exit("no run completed")


if __name__ == "__main__":
    main()
