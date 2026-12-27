#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 - "$@" <<'PY'
from pathlib import Path
import json, os, re, subprocess, tempfile
import sys
from scripts.week7_model import select, check_size, check_existing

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

args = sys.argv[1:]
if args == ["--check-read"]:
    r2_config(".r2.env")
    print("Read file structure OK; permissions at R2 not tested")
    raise SystemExit(0)
preview = args[:1] == ["--preview"]
repo, revision, cap = select(args[1:] if preview else args)
prefix = repo.split("/")[1] + "/" + revision + "/"
credentials = {} if preview else r2_config(".r2-upload.env")
help_text = subprocess.check_output(["hf", "download", "--help"], text=True)
if not all(flag in help_text for flag in ("--revision", "--local-dir")):
    raise SystemExit("Check the installed HF CLI before uploading")

with tempfile.TemporaryDirectory() as tmp:
    aws_env = dict(credentials, PATH=os.environ["PATH"], HOME=tmp,
                   AWS_PAGER="", AWS_EC2_METADATA_DISABLED="true")
    def aws(*args):
        cmd = ["aws", "--endpoint-url", credentials["AWS_ENDPOINT_URL_S3"], *args]
        return subprocess.check_output(cmd, env=aws_env, text=True)

    def objects():
        listing = json.loads(aws("s3api", "list-objects-v2", "--bucket", "models",
                                 "--prefix", prefix, "--output", "json"))
        return {item["Key"]: item["Size"] for item in listing.get("Contents", [])}

    folder = Path(tmp) / "model"
    subprocess.run(["hf", "download", repo, "--revision", revision, "--local-dir", str(folder)], check=True)
    expected = {}
    for path in folder.rglob("*"):
        relative = path.relative_to(folder).as_posix()
        if relative.startswith(".cache/"):
            continue
        if path.is_symlink():
            raise SystemExit("Unexpected symlink in downloaded snapshot")
        if path.is_file():
            expected[prefix + relative] = path.stat().st_size
    if not all(prefix + f in expected for f in ("config.json", "tokenizer.json")):
        raise SystemExit("Missing model configuration or tokenizer")
    if not any(k.endswith(".safetensors") and size > 100_000_000 for k, size in expected.items()):
        raise SystemExit("No model weights found")
    check_size(expected, cap)
    if preview:
        print("Local preview:", len(expected), "objects,", sum(expected.values()), "bytes,", prefix)
        raise SystemExit(0)
    # An interrupted run leaves part of the snapshot behind. Resume it, but never overwrite what differs.
    check_existing(objects(), expected)
    aws("s3", "sync", str(folder), "s3://models/" + prefix, "--exclude", ".cache/*",
        "--no-follow-symlinks", "--size-only", "--only-show-errors")
    if objects() != expected:
        raise SystemExit("R2 object names or lengths differ; stop before benchmarking")
    print("Verified names and sizes:", len(expected), "objects,", sum(expected.values()), "bytes,", prefix)
PY
