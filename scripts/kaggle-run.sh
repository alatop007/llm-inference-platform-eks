#!/usr/bin/env bash
# usage: kaggle-run.sh <kernel.py in kaggle/> <slug> [time limit in seconds]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
SRC="$REPO/kaggle"
CODE="${1:?usage: kaggle-run.sh <kernel.py> <slug> [limit]}"
SLUG="${2:?usage: kaggle-run.sh <kernel.py> <slug> [limit]}"
LIMIT="${3:-${KAGGLE_TIMEOUT:-5400}}"
[[ -f "$SRC/$CODE" ]] || { echo "no $SRC/$CODE" >&2; exit 1; }
# the API hands out a P100 unless asked. each kernel exits at once if it still is not a T4.
ACC="${KAGGLE_ACCELERATOR:-NvidiaTeslaT4}"

# `six` is imported by kaggle 2.2.5 and not declared, so a bare uvx run dies on import
if command -v kaggle >/dev/null; then K=(kaggle); else
  command -v uvx >/dev/null || { echo "need kaggle or uvx on PATH" >&2; exit 1; }
  K=(uvx --quiet --with six kaggle)
fi

# env wins so a second account can override without editing a tracked file
CREDS="${KAGGLE_CONFIG:-$HOME/.kaggle/kaggle.json}"
if [[ -n "${KAGGLE_USER:-}" ]]; then USER_NAME="$KAGGLE_USER"
elif [[ -f "$CREDS" ]]; then
  USER_NAME="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))['username'])" "$CREDS")"
else
  echo "no $CREDS and no KAGGLE_USER set." >&2
  echo "get a token: kaggle.com/settings -> API -> Create New Token, then chmod 600 it" >&2
  exit 1
fi

WORK="$(mktemp -d)"; trap 'rm -rf "$WORK"' EXIT
# a kernel is one file, so repo files it needs are inlined as base64 at push time
python3 - "$SRC/$CODE" "$WORK/$CODE" "$REPO" <<'PY'
import base64, pathlib, re, sys
src, dst, repo = map(pathlib.Path, sys.argv[1:])
inline = lambda m: base64.b64encode((repo / m.group(1)).read_bytes()).decode()
dst.write_text(re.sub(r"__EMBED_B64:([\w./-]+)__", inline, src.read_text()))
PY
sed -e "s/__KAGGLE_USER__/$USER_NAME/" -e "s/__SLUG__/$SLUG/g" -e "s/__CODE_FILE__/$CODE/" \
  "$SRC/kernel-metadata.json.tmpl" > "$WORK/kernel-metadata.json"
python3 -c "import json,sys;json.load(open(sys.argv[1]))" "$WORK/kernel-metadata.json"

REF="$USER_NAME/$SLUG"
echo "pushing $REF (private, accelerator $ACC, limit ${LIMIT}s)"
"${K[@]}" kernels push -p "$WORK" --accelerator "$ACC" -t "$LIMIT" 2>&1 | tail -3

# status strings look like KernelWorkerStatus.RUNNING, so match lowercase on the tail
echo "polling every 30s"
for _ in $(seq $(( LIMIT / 30 + 20 ))); do
  raw="$("${K[@]}" kernels status "$REF" 2>&1 | tr -d '\n')"
  low="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
  printf '  [%s] %s\n' "$(date +%H:%M:%S)" "${raw##*status }"
  case "$low" in *complete*|*error*|*cancel*) break ;; esac
  python3 -c "import time;time.sleep(30)"
done

OUT="${KAGGLE_OUT:-$SRC/out/$SLUG}"
mkdir -p "$OUT"
"${K[@]}" kernels output "$REF" -p "$OUT" >/dev/null 2>&1 || true
LOG="$OUT/$SLUG.log"
[[ -f "$LOG" ]] || { echo "no log retrieved. check https://www.kaggle.com/code/$REF" >&2; exit 1; }

# the log is a json array of {stream,data} records, not plain text
python3 - "$LOG" <<'PY'
import json, sys, pathlib
raw = pathlib.Path(sys.argv[1]).read_text()
try:
    lines = [e.get("data", "").rstrip() for e in json.loads(raw)]
except Exception:
    lines = raw.splitlines()
txt = "\n".join(l for l in lines if l.strip())
pathlib.Path(sys.argv[1]).with_suffix(".txt").write_text(txt)
i = txt.find("RESULTS")
print(txt[i:] if i != -1 else "\n".join(txt.splitlines()[-25:]))
PY
echo
echo "files in $OUT:"; ls "$OUT"
