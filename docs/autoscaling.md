# Autoscaling on the queue

KEDA 2.21.2 adds a vLLM replica when more than 5 requests are waiting. Tested 2026-12-27 on kind with
Qwen2.5-0.5B on CPU, not on a GPU yet. Settings: [autoscale.yaml](../lab/values/autoscale.yaml) and the
chart's [scaledobject.yaml](../charts/vllm/templates/scaledobject.yaml).

## Cap the running requests, or there is no queue

Left alone, vLLM starts every request it can fit. It gets slow, but nothing waits, so a trigger on
waiting requests has nothing to react to. 24 requests at once:

| | No cap | `--max-num-seqs 8` |
|---|---|---|
| Running / waiting | 24 / 0 | 8 / 16 |
| p95 gap between tokens | 686 ms | 336 ms |
| p95 time to first token | 13 s | 85 s |

Without the cap, one reading showed 22 waiting while the prompts loaded, then 0 for the rest. The T4
did the same: 16 running, never more than 1 waiting, and the latency target missed in 2 of 3 runs.
The cap is 8 because that is the [tested limit](slo.md). The chart refuses to autoscale without one.

## One spike

| Time | What happened |
|---|---|
| 22:16:55 | Prometheus shows 16 waiting |
| 22:16:59 | KEDA asks for 2 replicas. The second is Pending: `Insufficient cpu` |
| 22:20:10 | Queue empty |
| 22:21:00 | Back to 1 replica |

All 48 requests finished. This node has CPU for one replica, so the second never ran. On EKS, that
Pending pod is what makes Karpenter add a GPU node. Every sample:
[wk8-kind-spike.csv](../benchmarks/wk8-kind-spike.csv).

## Queue depth is not cache pressure

The queue counts requests. The KV cache counts tokens. Many short requests build a queue while the
cache stays empty: here it peaked at 2.3% with 16 waiting. A few very long chats can fill the cache
with nobody waiting. The second trigger, KV cache above 85%, is for that case. It has not fired yet.

## Settings that are easy to get wrong

- **`ignoreNullValues: "false"`.** By default KEDA reads a missing metric as 0. I pointed it at
  `vllm:gpu_cache_usage_perc`, a name vLLM no longer has, and it reported Ready. With `false` it
  reports an error.
- **`metricType: Value` for the cache.** The default divides by the number of replicas, which is
  wrong for a percentage.
- **`stabilizationWindowSeconds`, not `cooldownPeriod`.** `cooldownPeriod` only applies when scaling to
  zero. The lab uses 60 s, the chart default is 300 s.
- **No `replicas` in the Deployment.** Otherwise every `helm upgrade` resets the count.

## Limits

- It reacts once requests are already waiting, so those requests miss the first-token target.
- A new replica takes minutes to load. Requests already queued stay on the old pod.

## Run it

```bash
helm upgrade --install keda keda --repo https://kedacore.github.io/charts --version 2.21.2 \
  -n keda --create-namespace --wait
helm -n week7 upgrade --install vllm-small charts/vllm -f lab/values/small-cpu.yaml -f lab/values/autoscale.yaml
scripts/week8-spike.sh OUT_DIR 24 48 330
```

On a single small node, scale the Deployment to 0 before the second command. A rolling update needs
room for two pods and would wait forever.
