# Serving language models on Kubernetes

How do you know a second GPU is helping? I started by counting replicas. Then I ran a test with fake engines:
the new replica was Ready, and it answered **none of 112 ordinary calls**. My gateway was still reusing its
connections to the old one.

So this repo follows a request from the gateway to the pod that finishes it. A scale-out is done when the new
replica has written its first whole answer, not when Kubernetes says Ready.

It serves two Qwen models with vLLM, behind one gateway, and adds a replica when requests start to queue.

**Status (2027-01-02):** the model numbers below are real, from free T4s and a laptop CPU. Scaling was rehearsed
with simulated nodes. **Nothing has run on EKS yet**, so there is no EKS latency, no cost per million tokens and no
real Spot interruption here.

## What serves a request

```mermaid
flowchart LR
    Client --> Gateway["Gateway, FastAPI"]
    Gateway -->|small| S["vLLM, Qwen2.5-0.5B"]
    Gateway -->|chat| C["vLLM, Qwen2.5-1.5B<br/>1 or 2 replicas"]
    R2[("Model files in R2")] -->|init container| S & C
    S & C -->|metrics| Prometheus --> Grafana
    Prometheus -->|queue, KV cache| KEDA["KEDA and HPA"]
    KEDA -->|replicas| C
    C -.->|pod with no room| Karpenter
    Karpenter -.->|Spot GPU node| C
```

The gateway picks the model, not the least busy GPU. Which replica should get a conversation is a separate
[routing experiment](docs/deep-dives/routing-tier.md). There is room for two GPUs: two copies of `chat`, or one of
each model.

## Check it in five minutes, free

Needs Git and Python 3. It reads the saved results and starts nothing.

```bash
git clone https://github.com/alatop007/llm-inference-platform-eks.git
cd llm-inference-platform-eks
python3 - <<'PY'
import csv
def rows(name):
    return list(csv.DictReader(open(f"benchmarks/{name}.csv", newline="")))
for n in ("4", "8", "16"):
    runs = [r for r in rows("wk7-serving") if r["concurrency"] == n and r["prompt_cache"] == "cold"]
    print(n, "at once:", ", ".join(r["ttft_p95_ms"] + " ms " + r["verdict"] for r in runs))
for gateway in ("reuses connections", "new connection per call"):
    runs = [r for r in rows("wk8-spread")
            if (r["gateway"], r["calls"], r["phase"]) == (gateway, "plain", "two replicas")]
    old, new = (sum(int(r[pod]) for r in runs) for pod in ("first", "second"))
    print(f"{gateway}: the new replica answered {new} of {old + new}")
PY
```

```text
4 at once: 450.6 ms pass, 456.0 ms pass
8 at once: 854.5 ms pass, 836.9 ms pass
16 at once: 1542.7 ms miss, 1557.4 ms miss, 1455.5 ms pass
reuses connections: the new replica answered 0 of 112
new connection per call: the new replica answered 95 of 180
```

## Measurements

One T4, Qwen2.5-1.5B in fp16, 100 requests per run, 512 tokens in and 256 out. TTFT is the time to the first token,
ITL the gap between tokens. The targets are p95 TTFT under 1,500 ms and p95 ITL under 60 ms.

| Requests at once | Output tok/s | p95 TTFT, ms | p95 ITL, ms | Runs inside both targets |
|---:|---|---|---|---|
| 4 | 209, 206 | 451, 456 | 18, 18 | 2 of 2 |
| **8** | 334, 335 | 854, 837 | 21, 21 | **2 of 2** |
| 16 | 471, 480, 513 | 1,543, 1,557, 1,455 | 28, 27, 25 | 1 of 3 |

So the limit is 8 per T4. 9 to 15 are untested. [Report](benchmarks/wk7-serving.md)

| Question | Answer |
|---|---|
| Does GPU utilization say when to scale? | no: [100% with 1 request open, and with 16](docs/decisions/002-autoscaling.md) |
| Is a smaller format better? (3B, T4) | int4 is [1.5x fp16 at 16 at once](benchmarks/wk6-quant.md), and 6 of 30 answers got worse. FP8 was fast and wrong on all 30 |
| Does deleting a pod cut off its answer? (0.5B, CPU) | no, [5 of 5 finished](benchmarks/wk7-drain.md). With one replica, 27 of 31 new calls failed meanwhile |
| How fast does a queue become a node? (simulated) | [8 s to order it, 93 s until the pod lands](docs/autoscaling.md). No image pull or model load in that |
| Does cache-aware routing help? (two T4s) | follow-ups start [about 4x sooner](docs/deep-dives/routing-tier.md). p95 over all calls is no better |
| Can it backfire? (same) | yes: with one shared prompt and no cap, 161 of 161 calls went to one GPU |
| Queue to first whole answer on EKS, cost per million tokens, calls lost to Spot | **not measured yet** |

How each number was taken, and the rest of them: [methodology](benchmarks/methodology.md).

## Design decisions

- [vLLM as the engine](docs/decisions/001-serving-engine.md): the same one on a T4, a laptop GPU and a CPU.
- [Scale on the queue, not GPU utilization](docs/decisions/002-autoscaling.md): with my own numbers.
- [Spot only, no on-demand fallback](docs/decisions/003-gpu-capacity.md): a lab can wait for a GPU. A product can't.
- [The EKS setup](docs/decisions/week7-eks.md): network, versions, teardown order.

## Find your way around

| | |
|---|---|
| Serving | [gateway](gateway/app.py), [Helm chart](charts/vllm/), [scaling triggers](charts/vllm/templates/scaledobject.yaml) |
| Running it | [SLOs](docs/slo.md), [runbook](docs/runbooks/inference.md), [dashboard](monitoring/inference.json), [queue alert](monitoring/queue-rule.yaml), [Spot drill](docs/spot.md) |
| Repeat a T4 run | `make kaggle-sweep`, `kaggle-quant` or `kaggle-routing`, free with a [Kaggle token](kaggle/README.md) |
| Repeat a laptop run | [cold start](benchmarks/wk6-coldstart.md#reproduce), [autoscaling](docs/autoscaling.md#run-it), [routing](lab/routing/), all on kind |
| EKS, **paid** | [terraform/](terraform/), tested against a mock provider, never applied. `make up` creates paid resources and asks first |

The tests are free and offline once installed. They need Python 3.12, Helm, and Docker for the alert rule:

```bash
pip install -r gateway/requirements.txt pytest pyyaml
python -m pytest -q gateway/test_app.py scripts/test_week*.py
```

## What's next

1. The EKS run: queue to first whole answer, cost per million tokens, and a real Spot interruption.
2. Shorter prompts against long new ones. First turns set p95 here, and no router made them faster.
3. How much spare capacity to keep, when a new GPU takes longer to arrive than a burst lasts.
