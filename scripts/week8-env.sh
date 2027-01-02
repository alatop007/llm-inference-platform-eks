# shellcheck shell=bash
# GPU Day shell, for bash or zsh. From the repo root, in every terminal:
#   source scripts/week8-env.sh
# AWS_PROFILE, W7_ACCOUNT and W7_CIDR come from ~/.local/state/llm-w7/private.env

if [ ! -r "$HOME/.local/state/llm-w7/private.env" ]; then
  echo "Missing ~/.local/state/llm-w7/private.env" >&2
  return 1
fi
# R2 keys left in the shell would win over the AWS profile.
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_ENDPOINT_URL AWS_ENDPOINT_URL_S3
set -a
# shellcheck disable=SC1091
. "$HOME/.local/state/llm-w7/private.env"
set +a
umask 077

export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1 AWS_PAGER=""
export W7_STATE="$HOME/.local/state/llm-w7/$W7_ACCOUNT-$AWS_REGION"
export TF_DATA_DIR="$W7_STATE/data" KUBECONFIG="$W7_STATE/eks.config" W7_CTX=week7-eks
export DAY="$W7_STATE/day" DOCKER_CONTEXT=default
mkdir -p "$DAY"
# v0.35.0 for amd64
export GPU_IMAGE=vllm/vllm-openai@sha256:2bc6605febd23ee04e059289f098f85346c403fb43c674df16279ed1aeb7d9ff
export VLLM_PY="${VLLM_PY:-$HOME/venvs/vllm/bin/python}"
CHAT_REV=$(awk -F'"' '/^  revision: "/ {print $2}' lab/values/chat-cpu.yaml)
export CHAT_REV

kc() { kubectl --context "$W7_CTX" "$@"; }
k() { kc -n week7 "$@"; }
hc() { helm --kube-context "$W7_CTX" "$@"; }
h() { hc -n week7 "$@"; }
tfout() { terraform -chdir=terraform output -raw "$1"; }

# The time in milliseconds, like the request log
stamp() { date +%s.%3N; }

# Points kubectl at llm-w7 and proves it may read what Helm reads. If this fails, nothing after it means anything.
reconnect() {
  if [ "$(aws sts get-caller-identity --query Account --output text)" = "$W7_ACCOUNT" ] &&
    aws eks update-kubeconfig --name llm-w7 --alias "$W7_CTX" --kubeconfig "$KUBECONFIG" > /dev/null &&
    kc auth can-i list secrets -n kube-system --request-timeout=20s > /dev/null; then
    echo "kubectl reaches llm-w7"
  else
    echo "No access to llm-w7. Stop here: don't read anything into what Helm or kubectl say next" >&2
    return 1
  fi
}

# gpu_deploy chat [more helm flags]
gpu_deploy() {
  local model=$1
  shift
  h upgrade --install "vllm-$model" charts/vllm -f "lab/values/$model-cpu.yaml" -f lab/values/gpu.yaml \
    --set-string image="$GPU_IMAGE" "$@" --wait --timeout 15m
}

ask() {
  curl -sS -N -w '\nHTTP %{http_code}\n' http://127.0.0.1:18080/v1/chat/completions \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"$1\",\"stream\":true,\"max_tokens\":48,\"messages\":[{\"role\":\"user\",\"content\":\"Name three planets.\"}]}"
}

# forward NAMESPACE TARGET LOCAL:REMOTE. Reconnects when it drops. Ctrl-C stops it.
forward() (
  trap 'exit 0' INT
  while :; do
    kc -n "$1" port-forward "$2" "$3"
    sleep 1
  done
)

# All four, in one terminal. Ctrl-C stops them all.
forwards() (
  trap 'kill 0' INT
  forward week7 svc/gateway 18080:8080 &
  forward week7 svc/vllm-chat 18001:8000 &
  forward monitoring svc/kps-kube-prometheus-stack-prometheus 9090:9090 &
  forward monitoring svc/kps-grafana 3000:80 &
  wait
)

# One line per series: service, value
prom() {
  curl -fsSG http://127.0.0.1:9090/api/v1/query --data-urlencode "query=$1" |
    python3 -c 'import json, sys
for r in json.load(sys.stdin)["data"]["result"]: print(r["metric"].get("service"), r["value"][1])'
}

echo "GPU Day shell ready"
