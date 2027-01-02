# llm-inference-platform-eks

vLLM inference on Kubernetes, heading to EKS: a model-router gateway, autoscaling on queue depth
and KV-cache pressure, observability and cost per token.

**Status:** the Helm chart, gateway and monitoring run on kind. The EKS Terraform passes its tests
against a mock AWS provider but has never been applied. `make up` creates paid AWS resources, and
asks you to type a confirmation first.

## Results so far

All on free hardware.

| Question | Result | Details |
|---|---|---|
| How far does batching go? (Llama-3.1-8B AWQ, T4, 128 requests) | 159 tok/s at `--max-num-seqs 8`, 273 at the default | [kv-cache-math](docs/deep-dives/kv-cache-math.md) |
| fp16, AWQ, GPTQ or FP8? (Qwen2.5-3B, T4) | int4 is 1.5x fp16 at concurrency 16; 6 of 30 answers got worse; FP8 output was broken | [report](benchmarks/wk6-quant.md), [matrix](docs/deep-dives/quantization.md) |
| R2 or Hugging Face for cold starts? (Qwen2.5-0.5B, kind, CPU) | no winner: median 204 s and 217 s | [report](benchmarks/wk6-coldstart.md) |
| Does deleting the pod cut off its answer? (Qwen2.5-0.5B, kind, CPU) | no, 5 of 5 finished; new calls fail for about 4.5 minutes with one replica | [report](benchmarks/wk7-drain.md) |
| How many requests at once can a T4 serve? (Qwen2.5-1.5B, fp16) | 8, with p95 TTFT at 854 ms; 16 missed the 1.5 s target in 2 of 3 runs | [report](benchmarks/wk7-serving.md) |
| What does the prefix cache save? (Qwen2.5-1.5B, T4, 2,000-token system prompt) | median first token from about 900 ms to 92 ms | [routing tier](docs/deep-dives/routing-tier.md) |
| Does cache-aware routing beat random? (two T4s, llm-d router) | follow-up turns start about 4x sooner; p95 over all calls is no better, because the slowest calls are all first turns | [routing tier](docs/deep-dives/routing-tier.md) |
| Can it backfire? (same, everyone shares one prompt) | yes: without `--max-num-seqs`, 161 of 161 calls went to one GPU, twice. Letting the router count its own open calls fixes it | [routing tier](docs/deep-dives/routing-tier.md) |
| How fast does a queue turn into a new node? (KEDA and Karpenter, simulated node) | 8 s to order it, 93 s until the replica lands on it | [autoscaling](docs/autoscaling.md) |
| Does the new replica get calls? (fake engines, 16 at once) | not at first: 0 of 56 until the gateway stopped reusing connections, then about half | [autoscaling](docs/autoscaling.md) |

None of the 3B formats met a 1.5 s p95 TTFT target at concurrency 16.

## Run it

Kaggle T4 runs need a Kaggle API token. See [kaggle/README.md](kaggle/README.md).

```bash
make kaggle-sweep    # batching sweep
make kaggle-quant    # quantization comparison
make kaggle-routing  # prefix cache, and routing across two T4s
```

The cold-start test needs Docker, kind, kubectl, the AWS CLI, the `hf` CLI and a private
Cloudflare R2 bucket called `models`. Put a read and write token in `.r2-upload.env` and a
read-only token in `.r2.env`, both mode 600, four lines each:

```
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
AWS_ENDPOINT_URL_S3=https://<account-id>.r2.cloudflarestorage.com
AWS_DEFAULT_REGION=auto
```

```bash
make models-upload   # copy the pinned model to R2 and check names and sizes
make cold-start      # six pod starts on a throwaway kind cluster, about 25 minutes
```

The vLLM pods are limited to 8 GiB. `make cold-start` will not overwrite
`benchmarks/wk6-coldstart.csv`, so move it aside first.

Before spending anything on EKS, check the account. This is read-only: GPU quota, Spot prices, the EKS
version and the node image.

```bash
AWS_PROFILE=... scripts/week8-preflight.sh
```

## Target architecture

```mermaid
flowchart LR
    Client --> Gateway
    Gateway --> A[vLLM, model A]
    Gateway --> B[vLLM, model B]
    A & B -->|/metrics| Prometheus --> Grafana
    Prometheus --> KEDA -->|replicas| A & B
    KEDA -.->|pending pods| Karpenter --> GPU[GPU spot nodes]
```

## Layout

```
benchmarks/   results, plots, reports
docs/         deep dives, SLOs, error budget, autoscaling, Spot
kaggle/       free T4 experiments
lab/          kind config, pod manifests, simulated nodes, the llm-d router
scripts/      one script per make target
charts/       the vLLM Helm chart, with autoscaling
gateway/      routes by model name
monitoring/   dashboard and scrape config
terraform/    EKS, tested but never applied
```
