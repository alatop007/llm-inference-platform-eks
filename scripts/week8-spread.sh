#!/usr/bin/env bash
# Send steady load while a second replica arrives and the first one leaves. Fake engines and
# gateway/app.py as it is on disk, in a namespace of their own. About a minute, free.
# GATEWAY_APP=other/app.py tests another version, also at the same time.
#   KUBE_CONTEXT=kind-llm-w7 scripts/week8-spread.sh OUT_DIR AT_ONCE
# At 20 or fewer the gateway can reuse connections. Above that httpcore closes them all.
set -euo pipefail
out=${1:?output directory} at_once=${2:?calls at once per model}
[[ ${KUBE_CONTEXT:?} == kind-* ]] || { echo "refusing: $KUBE_CONTEXT is not a kind cluster" >&2; exit 1; }
image=${GATEWAY_IMAGE:-week7-gateway:local2}
cd "$(dirname "$0")/.."
mkdir "$out"
ns=spread-$(basename "$out")
k() { kubectl --context "$KUBE_CONTEXT" -n "$ns" "$@"; }
k create namespace "$ns"
trap 'k delete namespace "$ns" --wait=false' EXIT
k create configmap code --from-file=lab/spread.py --from-file=app.py="${GATEWAY_APP:-gateway/app.py}"

app() { # name, port, command
  cat <<YAML
apiVersion: v1
kind: Service
metadata: {name: $1}
spec: {selector: {app: $1}, ports: [{port: $2}]}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: $1}
spec:
  selector: {matchLabels: {app: $1}}
  template:
    metadata: {labels: {app: $1}}
    spec:
      terminationGracePeriodSeconds: 120
      volumes: [{name: code, configMap: {name: code}}]
      containers:
        - name: main
          image: $image
          command: [python, -m, uvicorn, $3, --host, 0.0.0.0, --port, "$2", --no-access-log]
          workingDir: /code
          env: [{name: PYTHONDONTWRITEBYTECODE, value: "1"}]
          volumeMounts: [{name: code, mountPath: /code}]
          readinessProbe: {httpGet: {path: /health, port: $2}, periodSeconds: 1}
          lifecycle: {preStop: {sleep: {seconds: 10}}} # as in charts/vllm
---
YAML
}
{ app vllm-small 8000 "--factory, spread:engine"; app vllm-chat 8000 "--factory, spread:engine"; app gateway-small 8080 app:app; app gateway-chat 8080 app:app; } | k apply -f -
k wait deploy --all --for=condition=Available --timeout=60s

k exec -i deploy/gateway-small -- python /code/spread.py load 45 "$at_once" > "$out/calls.jsonl" & load=$!
sleep 8
first=$(k get pods -l 'app in (vllm-small,vllm-chat)' -o name)
k scale deploy vllm-small vllm-chat --replicas=2
k wait deploy vllm-small vllm-chat --for=jsonpath='{.status.readyReplicas}'=2 --timeout=30s
ready=$(date +%s.%N)
sleep 14
# Lowest cost is deleted first, so the pod that has all the connections is the one that goes.
# shellcheck disable=SC2086
k annotate $first controller.kubernetes.io/pod-deletion-cost=-100
k scale deploy vllm-small vllm-chat --replicas=1
leaving=$(date +%s.%N)
wait $load
echo "$ready $leaving" > "$out/times.txt"
python3 lab/spread.py summary "$out/calls.jsonl" "$ready" "$leaving" | tee "$out/summary.txt"
