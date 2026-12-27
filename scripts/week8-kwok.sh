#!/usr/bin/env bash
# Karpenter with simulated nodes in an existing kind cluster. Free, no AWS.
#   KUBE_CONTEXT=kind-llm-w7 scripts/week8-kwok.sh up|gpu-check|down
# Take it down before using the gateway: a simulated pod reports Ready and gets real traffic.
set -euo pipefail
: "${KUBE_CONTEXT:?}"
[[ $KUBE_CONTEXT == kind-* ]] || { echo "refusing: $KUBE_CONTEXT is not a kind cluster" >&2; exit 1; }
cd "$(dirname "$0")/.."
version=v1.9.1 # the core release inside AWS Karpenter 1.9.5
src=${KARPENTER_SRC:-$HOME/.cache/karpenter-kwok/$version}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
# Karpenter's own scripts use the current context, so give them a config with only this one.
kubectl config view --minify --flatten --context "$KUBE_CONTEXT" > "$tmp/config"
export KUBECONFIG="$tmp/config" KIND_CLUSTER_NAME="${KUBE_CONTEXT#kind-}" KO_DOCKER_REPO=kind.local
export PATH="$PATH:$HOME/go/bin"

# The simulator sets limits only, which Kubernetes also reserves. Its default of 2 CPU fills a laptop.
simulator() { CPU_RESOURCES=250m MEMORY_RESOURCES=256Mi "$src/hack/install-kwok.sh"; }

gpu_pool() {
  sed 's/{group: karpenter.k8s.aws, kind: EC2NodeClass, name: gpu}/{group: karpenter.kwok.sh, kind: KWOKNodeClass, name: instant}/' \
    lab/eks/nodepool-gpu-spot.yaml > "$tmp/gpu.yaml"
  grep -q KWOKNodeClass "$tmp/gpu.yaml" || { echo "nodeClassRef in lab/eks changed, update gpu_pool" >&2; exit 1; }
  kubectl apply -f "$tmp/gpu.yaml"
}

case ${1:-} in
  up)
    command -v ko > /dev/null || { echo "missing ko: go install github.com/google/ko@latest" >&2; exit 1; }
    [[ -d $src ]] || git -c advice.detachedHead=false clone -q --depth 1 --branch $version \
      https://github.com/kubernetes-sigs/karpenter "$src"
    image=$(cd "$src" && GOFLAGS=-p=3 ko build sigs.k8s.io/karpenter/kwok)
    simulator
    kubectl apply -f "$src/kwok/charts/crds" -f lab/kwok/instance-types.yaml
    helm upgrade --install karpenter "$src/kwok/charts" -n kube-system --skip-crds -f lab/kwok/karpenter.yaml \
      --set controller.image.repository="${image%:*}" --set controller.image.tag="${image##*:}" --wait --timeout 60s ||
      { kubectl -n kube-system logs deploy/karpenter --tail=20 >&2; exit 1; }
    kubectl apply -f lab/kwok/nodepool.yaml
    gpu_pool
    kubectl wait --for=condition=Ready nodepool --all --timeout=60s
    ;;
  gpu-check)
    # Three GPU replicas against the real pool: two nodes, and the limit stops the third.
    kubectl create namespace gpu-check
    helm template gpu-check charts/vllm -n gpu-check -f lab/values/small-cpu.yaml -f lab/values/gpu.yaml \
      --set image=vllm/vllm-openai:v0.35.0 --set replicas=3 | kubectl -n gpu-check apply -f -
    kubectl -n gpu-check wait deploy/gpu-check --for=jsonpath='{.status.readyReplicas}'=2 --timeout=60s
    kubectl get nodeclaims -L karpenter.sh/capacity-type
    kubectl -n gpu-check get pods -o wide
    # Pending alone proves nothing this early, so wait for Karpenter to name the limit.
    refused=
    for _ in {1..20}; do
      refused=$(kubectl -n gpu-check get events --field-selector reason=FailedScheduling \
        -o jsonpath='{range .items[*]}{.message}{"\n"}{end}' | awk '/exceed limits/ && !seen++' || true)
      [[ -n $refused ]] && break
      sleep 1
    done
    [[ -n $refused ]] || { echo "Karpenter never reported the limit" >&2; exit 1; }
    echo "$refused"
    kubectl get nodeclaims --no-headers | wc -l | xargs echo "nodes:"
    kubectl delete namespace gpu-check
    kubectl delete nodeclaim -l karpenter.sh/nodepool=gpu-spot
    ;;
  down)
    kubectl delete namespace gpu-check --ignore-not-found
    # Nodes first. Without Karpenter running, their finalizers never clear.
    kubectl delete nodepool --all
    kubectl wait --for=delete nodeclaim --all --timeout=3m
    helm uninstall karpenter -n kube-system --wait
    UNINSTALL=true simulator
    kubectl delete -f "$src/kwok/charts/crds" -f lab/kwok/instance-types.yaml
    kubectl get nodes
    ;;
  *) echo "usage: $0 up|gpu-check|down" >&2; exit 2 ;;
esac
