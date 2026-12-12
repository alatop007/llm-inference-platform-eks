#!/usr/bin/env bash
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/../kaggle"
SLUG="llm-wk5-sweep"
# the API hands out a P100 unless asked. sweep.py exits at once if it still is not a T4.
ACC="${KAGGLE_ACCELERATOR:-NvidiaTeslaT4}"
LIMIT="${KAGGLE_TIMEOUT:-5400}"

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
cp "$SRC/sweep.py" "$WORK/sweep.py"
sed "s/__KAGGLE_USER__/$USER_NAME/" "$SRC/kernel-metadata.json.tmpl" > "$WORK/kernel-metadata.json"
python3 -c "import json,sys;json.load(open(sys.argv[1]))" "$WORK/kernel-metadata.json"

REF="$USER_NAME/$SLUG"
echo "pushing $REF (private, GPU on, accelerator $ACC, limit ${LIMIT}s)"
"${K[@]}" kernels push -p "$WORK" --accelerator "$ACC" -t "$LIMIT" 2>&1 | tail -3

# status strings look like KernelWorkerStatus.RUNNING, so match lowercase on the tail
echo "polling every 30s, expect about 11 minutes"
for _ in $(seq 120); do
  raw="$("${K[@]}" kernels status "$REF" 2>&1 | tr -d '\n')"
  low="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
  printf '  [%s] %s\n' "$(date +%H:%M:%S)" "${raw##*status }"
  case "$low" in *complete*|*error*|*cancel*) break ;; esac
  python3 -c "import time;time.sleep(30)"
done

OUT="${KAGGLE_OUT:-$SRC/out}"
mkdir -p "$OUT"
"${K[@]}" kernels output "$REF" -p "$OUT" >/dev/null 2>&1 || true
LOG="$(find "$OUT" -name "$SLUG.log" -newermt '-3 hours' | head -1)"
[[ -n "$LOG" ]] || { echo "no log retrieved. check https://www.kaggle.com/code/$REF" >&2; exit 1; }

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
