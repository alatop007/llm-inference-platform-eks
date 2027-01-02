#!/usr/bin/env bash
# Send a burst through the gateway and record the scale-out it causes.
#   KUBE_CONTEXT=kind-llm-w7 VLLM=~/venvs/vllm/bin/vllm MODEL_DIR=<tokenizer dir> \
#     scripts/week8-spike.sh OUT_DIR AT_ONCE PROMPTS SECONDS
# Needs port-forwards: gateway on 18080, Prometheus on 9090. BASE_URL and PROMETHEUS point it elsewhere.
# Exits non-zero if the load, the recording or the result is bad. The recording is shown either way.
set -euo pipefail
out=${1:?output directory} at_once=${2:?requests at once} prompts=${3:?prompts} seconds=${4:?seconds to record}
: "${KUBE_CONTEXT:?}" "${VLLM:?path to the vllm command}" "${MODEL_DIR:?}"
here=$(cd "$(dirname "$0")" && pwd)
mkdir "$out"
# New prompts per run, so nothing is answered from the prefix cache.
seed=$(basename "$out" | cksum | cut -d' ' -f1)
python3 "$here/week8_timeline.py" "$out/timeline.csv" --context "$KUBE_CONTEXT" \
  --release "${RELEASE:-vllm-small}" --seconds "$seconds" \
  --prometheus "${PROMETHEUS:-http://127.0.0.1:9090}" > "$out/timeline.txt" 2>&1 &
recorder=$!
failed=0 loaded=0 recorded=0
HF_HUB_OFFLINE=1 VLLM_NO_USAGE_STATS=1 CUDA_VISIBLE_DEVICES='' "$VLLM" bench serve --backend openai \
  --model "$MODEL_DIR" --served-model-name "${MODEL:-small}" --base-url "${BASE_URL:-http://127.0.0.1:18080}" \
  --endpoint /v1/completions --dataset-name random --seed "$seed" --random-input-len 64 \
  --random-output-len 128 --ignore-eos --max-concurrency "$at_once" --num-prompts "$prompts" \
  --percentile-metrics ttft,itl --metric-percentiles 50,95 --save-result --result-dir "$out" \
  --result-filename bench.json > "$out/bench.log" 2>&1 || loaded=$?
wait "$recorder" || recorded=$?
cat "$out/timeline.txt"
if (( loaded )); then echo "load failed with $loaded, see $out/bench.log" >&2; failed=1; fi
if (( recorded )); then echo "recorder failed with $recorded, see $out/timeline.txt" >&2; failed=1; fi
python3 "$here/week8_check.py" spike "$out" "$prompts" || failed=1
exit "$failed"
