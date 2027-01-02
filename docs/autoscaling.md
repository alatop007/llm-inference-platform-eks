# Autoscaling on the queue

KEDA 2.21.2 adds a vLLM replica when more than 5 requests are waiting. Tested 2026-12-27 on kind with
Qwen2.5-0.5B on CPU, not on a GPU yet. Settings: [autoscale.yaml](../lab/values/autoscale.yaml) and the
chart's [scaledobject.yaml](../charts/vllm/templates/scaledobject.yaml).
Why the queue and not GPU utilization: [decision 002](decisions/002-autoscaling.md).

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

All 48 requests finished. This node has CPU for one replica, so the second never ran. Every sample:
[wk8-kind-spike.csv](../benchmarks/wk8-kind-spike.csv).

## The same spike with somewhere to go

Karpenter 1.9.1 with simulated nodes, and 32 requests instead of 48. The nodes are fake and take 85 s
to join, which is what a real `g4dn.xlarge` took on EKS. Everything that decides is real.

| Time | After the queue | What happened |
|---|---|---|
| 22:43:25 | 0 s | 16 waiting |
| 22:43:32 | 7 s | Second replica created, Pending |
| 22:43:33 | 8 s | Karpenter orders a node |
| 22:44:58 | 93 s | Node joins, replica scheduled on it |
| 22:45:25 | 120 s | Queue empty |
| 22:46:18 | 173 s | Back to 1 replica |
| 22:47:04 | 219 s | Empty node removed |

**Deciding takes 8 s. The machine takes the rest.** A real replica would still have to pull its image
and load the model at 93 s, so a two-minute spike is over before the second GPU helps. Every sample:
[wk8-kwok-scaleout.csv](../benchmarks/wk8-kwok-scaleout.csv).

The [GPU NodePool](../lab/eks/nodepool-gpu-spot.yaml) gets its own check. Three replicas brought up two
`g5.xlarge` Spot nodes, and Karpenter refused the third: `all available instance types exceed limits`.
So with two models running, neither can scale out.

This says nothing about Spot capacity, quota, IAM, image pulls or the GPU driver. Those need AWS. When the
EKS run exists, compare it stage by stage: queue to node ordered, ordered to joined, joined to placed. Don't
subtract one total from the other. This one ends before any image pull or model load.

## The second replica has to get calls

At first it got none. The gateway kept its connections open and reused them, and a connection stays on
the pod it first reached. Fake engines, 16 calls at once, not streaming:

| Gateway | Calls to the new replica | Median time |
|---|---|---|
| Reuses connections | 0 of 56 in each of two runs, 0 of 112 together | 4.0 s, no change |
| New connection per call | 53 of 93, then 42 of 87: 95 of 180 together | 4.0 s to 2.0 s |

Streaming calls spread either way, because the gateway closes those connections itself. So did plain
calls above 20 open connections, by accident, which is how a heavier test missed this. Every phase:
[wk8-spread.csv](../benchmarks/wk8-spread.csv). Run it with `scripts/week8-spread.sh OUT_DIR 16`.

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
- **Turn it on after the model is serving.** Helm 4's `--wait` waits for the ScaledObject too, and that
  stays in error until vLLM has metrics. Installed together, Helm timed out with the pod already Ready.
  Install with `--set maxSeqs=8`, then add `autoscale.yaml`. The pod doesn't restart.
- **No `replicas` in the Deployment.** Otherwise every `helm upgrade` resets the count.

## Limits

- It reacts once requests are already waiting, so those requests miss the first-token target.
- Requests already queued stay on the old pod.
- After a spike the extra GPU idles for about 10 minutes: 5 before the replica goes, 5 before the node does.

## Run it

```bash
helm upgrade --install keda keda --repo https://kedacore.github.io/charts --version 2.21.2 \
  -n keda --create-namespace --wait
helm -n week7 upgrade --install vllm-small charts/vllm -f lab/values/small-cpu.yaml -f lab/values/autoscale.yaml
scripts/week8-spike.sh OUT_DIR 24 48 330
```

It exits non-zero if a call failed, the result is incomplete or there are no queue readings.

On a single small node, scale the Deployment to 0 before the second command. A rolling update needs
room for two pods and would wait forever.

For the simulated nodes (needs Go and `ko`):

```bash
export KUBE_CONTEXT=kind-llm-w7
scripts/week8-kwok.sh up
scripts/week8-kwok.sh gpu-check
kubectl -n week7 port-forward pod/VLLM_POD 18001:8000   # in another terminal
BASE_URL=http://127.0.0.1:18001 scripts/week8-spike.sh OUT_DIR 24 32 270
scripts/week8-kwok.sh down
```

Send the load to the real pod, not the gateway. The simulated pod reports Ready, so the Service sends
it real requests.
