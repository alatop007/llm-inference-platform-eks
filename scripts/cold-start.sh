#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 - <<'PY'
from pathlib import Path
import json, os, re, subprocess, tempfile

revision = "7ae557604adf67be50417f59c2c2f167def9a775"

def r2_config(filename):
    subprocess.run(["git", "check-ignore", "-q", "--", filename], check=True)
    path = Path(filename)
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise SystemExit(f"Require a private regular file (mode 600): {filename}")
    lines = path.read_text(encoding="utf-8").splitlines()
    if len(lines) != 4 or not all("=" in line for line in lines):
        raise SystemExit("Expected exactly four unquoted NAME=value lines")
    fields = dict(line.split("=", 1) for line in lines)
    keys = {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ENDPOINT_URL_S3", "AWS_DEFAULT_REGION"}
    if set(fields) != keys or fields["AWS_DEFAULT_REGION"] != "auto":
        raise SystemExit("Check R2 variable names and region")
    if not re.fullmatch(r"https://[a-f0-9]{32}\.r2\.cloudflarestorage\.com", fields["AWS_ENDPOINT_URL_S3"]):
        raise SystemExit("Use the standard R2 account endpoint, no bucket path or trailing slash")
    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if not re.fullmatch(r"[A-Za-z0-9+/=_-]+", fields[key]):
            raise SystemExit("Invalid or missing R2 credential field")
    return fields

from datetime import datetime
import csv, hashlib, io, time

cluster = "llm-lab"
images = ["vllm/vllm-openai-cpu:v0.35.0-x86_64", "amazon/aws-cli:2.43.7"]
output = Path("benchmarks/wk6-coldstart.csv")
if output.exists() or output.is_symlink():
    raise SystemExit(f"Keep your evidence: {output} already exists. Archive it before a new series.")
r2_config(".r2.env")

def init_seconds(term):
    if term["exitCode"] != 0:
        raise ValueError("R2 init container failed")
    start, end = (datetime.fromisoformat(term[k].replace("Z", "+00:00"))
                  for k in ("startedAt", "finishedAt"))
    seconds = (end - start).total_seconds()
    if seconds < 0:
        raise ValueError("Invalid init timestamps")
    return seconds

def diagnostics(target, source):
    probes = [("pod", ("get", target, "-o", "json")), ("events", ("get", "events")),
              ("vllm", ("logs", target, "-c", "vllm", "--tail=100"))]
    if source == "r2":
        probes.append(("pull-model", ("logs", target, "-c", "pull-model", "--tail=100")))
    indicators = ("FailedScheduling", "Insufficient cpu", "Insufficient memory", "OOMKilled",
                  "ErrImageNeverPull", "ImagePullBackOff", "CreateContainerConfigError", "FailedMount",
                  "AccessDenied", "Forbidden", "NoSuchKey", "NoSuchBucket", "SignatureDoesNotMatch",
                  "403", "404", "429", "timeout", "bfloat16", "bf16", "AVX", "unsupported", "not supported",
                  "RuntimeError", "ValueError", "ImportError", "out of memory", "connection refused")
    for label, args in probes:
        try:
            text = kubectl(*args).lower()
        except subprocess.CalledProcessError as exc:
            print(target, label, "unavailable: kubectl exit", exc.returncode)
            continue
        hits = [item for item in indicators if item.lower() in text]
        print(target, label, ", ".join(hits) if hits else "no recognised indicator")

def engine_dtype(logs):
    types = {m.group(1) for line in logs.splitlines() if "engine" in line.lower() and "config" in line.lower()
             for m in re.finditer(r"\bdtype=(?:torch\.)?(bfloat16|float16|float32)\b", line)}
    if len(types) != 1:
        raise ValueError("Missing or conflicting effective engine dtype in vLLM log. Do not mix settings.")
    return types.pop()

def run_receipt(text, dtypes):
    if len(dtypes) != 6 or len(set(dtypes)) != 1:
        raise ValueError("The six starts did not use a single effective dtype")
    if "auto" == "float32" and dtypes[0] != "float32":
        raise ValueError("The engine did not honour the requested float32 setting")
    return {"revision": revision, "dtype": "auto", "effective_dtype": dtypes[0],
            "date": datetime.now().date().isoformat(), "csv_sha256": hashlib.sha256(text.encode()).hexdigest()}


def measure(source, number):
    name = "vllm-" + source
    target = "pod/" + name
    begin = time.monotonic()
    kubectl("create", "-f", f"lab/models/{name}.yaml")
    try:
        kubectl("wait", "--for=condition=Ready", target, "--timeout=15m")
    except subprocess.CalledProcessError:
        diagnostics(target, source)
        raise
    elapsed = time.monotonic() - begin
    status = json.loads(kubectl("get", target, "-o", "json"))["status"]
    if not any(c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"]):
        diagnostics(target, source)
        raise SystemExit(f"{target} lost readiness")
    fetch = ""
    if source == "r2":
        init, = status["initContainerStatuses"]
        if init["name"] != "pull-model":
            raise SystemExit("Unexpected init container")
        duration = init_seconds(init["state"]["terminated"])
        if duration > elapsed + 1:
            raise SystemExit("Init duration inconsistent with total start time")
        fetch = f"{duration:.3f}"
    logs = kubectl("logs", target, "-c", "vllm")
    effective = engine_dtype(logs)
    for line in logs.splitlines():
        if "Model loading took" in line or "KV cache size" in line:
            print(line)
    kubectl("delete", target, "--wait=true", "--timeout=2m")
    print(f"{source} round {number}: dtype {effective}; ready {elapsed:.3f}s; init {fetch or 'not measured'}",
          flush=True)
    return [source, number, f"{elapsed:.3f}", fetch], effective


with tempfile.TemporaryDirectory() as tmp:
    cfg = str(Path(tmp) / "config")
    env = dict(os.environ, KUBECONFIG=cfg, KIND_EXPERIMENTAL_PROVIDER="docker")
    def run(*cmd):
        return subprocess.check_output(cmd, text=True, env=env)

    def kubectl(*args):
        return run("kubectl", "--kubeconfig", cfg, "--context", "kind-llm-lab", "-n", "week6", *args)

    if cluster in run("kind", "get", "clusters").splitlines():
        raise SystemExit("llm-lab already exists. Stop; do not reuse or delete it.")
    print("Model revision:", revision, "dtype: auto", flush=True)
    for image in images:
        run("docker", "pull", image)
    run("kind", "create", "cluster", "--name", cluster, "--config", "lab/kind.yaml",
        "--kubeconfig", cfg, "--wait", "2m")
    try:
        # Not `kind load docker-image`: on Docker's containerd store it saves the whole
        # multi-arch index and the import fails on the platforms never pulled.
        archive = str(Path(tmp) / "images.tar")
        run("docker", "save", "--platform", "linux/amd64", "-o", archive, *images)
        run("kind", "load", "image-archive", archive, "--name", cluster)
        Path(archive).unlink()
        run("kubectl", "--kubeconfig", cfg, "--context", "kind-llm-lab", "create", "namespace", "week6")
        kubectl("create", "secret", "generic", "r2-creds", "--from-env-file=.r2.env")
        for source in ("r2", "hf"):
            manifest = f"lab/models/vllm-{source}.yaml"
            obj = json.loads(kubectl("create", "--dry-run=server", "-f", manifest, "-o", "json"))
            if obj["kind"] != "Pod" or obj["metadata"]["name"] != "vllm-" + source:
                raise SystemExit("Mismatched manifest")
            args = obj["spec"]["containers"][0]["args"]
            if args[args.index("--dtype") + 1] != "auto":
                raise SystemExit("Different dtype: regenerate both manifests and the timer")
            if source == "hf":
                if any(args[args.index(flag) + 1] != revision for flag in ("--revision", "--tokenizer-revision")):
                    raise SystemExit("Different HF revision")
            elif f"s3://models/Qwen2.5-0.5B-Instruct/{revision}/" not in obj["spec"]["initContainers"][0]["args"]:
                raise SystemExit("Different R2 prefix")
        samples = [measure(source, number) for number in (1, 2, 3) for source in ("r2", "hf")]
        rows, dtypes = zip(*samples)
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        writer.writerow(["source", "run", "ready_s", "fetch_s"])
        writer.writerows(rows)
        text = buf.getvalue()
        record = run_receipt(text, dtypes)
        with output.open("x", newline="", encoding="utf-8") as stream:
            stream.write(text)
        print("Six measurements written:", output)
        print("Run receipt for 4.12:", json.dumps(record), flush=True)
    finally:
        # Docker can time out killing a busy node; the next attempt usually works.
        for attempt in (1, 2, 3):
            try:
                run("kind", "delete", "cluster", "--name", cluster)
                break
            except subprocess.CalledProcessError:
                if attempt == 3:
                    print("Cluster left behind. Run: kind delete cluster --name", cluster)
                    raise
                time.sleep(15)
PY
