# Slow answers, missing replicas, cut streams

Everything here only reads. Set the context once and check it is the cluster you mean:

```bash
export LAB_CONTEXT=kind-llm-w7
k() { kubectl --context "$LAB_CONTEXT" -n week7 "$@"; }
k get deploy,pod,svc,endpointslices -o wide
k get scaledobjects,hpa
k get events --sort-by=.lastTimestamp | tail -20
```

`the server doesn't have a resource type "scaledobjects"` means KEDA isn't installed. It doesn't mean zero replicas.

## Start from what you see

| You see | Look at | Usually |
|---|---|---|
| 400 | the `model` field, `stream`, `n` | only `small` and `chat`, one answer per call. A prompt that is too long is vLLM's own 400 |
| 500 while a pod is being deleted | `k get pods` | the old pod is draining and no other replica is Ready |
| 502 | `k get endpointslices` | no Ready pod behind that model. The gateway's own `/health` doesn't check the models |
| 504 | requests running and waiting | over 180 s to answer, or 5 s to connect |
| Slow first token, requests waiting | replicas | past [8 at once](../slo.md) per T4. Add a replica or send less |
| Slow first token, nothing waiting | prompt length, `--max-num-seqs` | a long new prompt. Or no cap, which hides the queue |
| Requests waiting, no second replica | `k describe scaledobject vllm-chat` | no metric, already at the maximum, or [no cap](../autoscaling.md) |
| Second replica Pending | `k describe pod`, and `kubectl get nodeclaims` with Karpenter | no room, no Spot, no quota, or both GPUs already in use. It waits [on purpose](../decisions/003-gpu-capacity.md) |
| Second replica Running, not Ready | `k logs POD -c pull-model`, then `-c vllm` | still fetching or loading the model |
| Two Ready, one doing the work | `vllm:num_requests_running` by pod | calls stuck to old connections, or the queue was there first |
| 200, but the answer stops short | the gateway log | `truncated` or `error`. `cancelled` is the client leaving |

## Follow one request

Every valid call gets an ID. Streams return it as `X-Request-ID`, and you can send your own: 32 letters or digits.

```bash
k logs deploy/gateway --since=30m | grep 'id='
```

```text
id=... model=chat outcome=complete
```

The same ID goes to vLLM. Answers also carry `system_fingerprint`, the name of the pod that wrote them.

## Ask Prometheus

```bash
kubectl --context "$LAB_CONTEXT" -n monitoring port-forward svc/prometheus-operated 9090
```

One at a time, at http://127.0.0.1:9090:

```promql
up{namespace="week7"}
sum by (pod) (vllm:num_requests_waiting{namespace="week7",service="vllm-chat"})
sum by (pod) (vllm:num_requests_running{namespace="week7",service="vllm-chat"})
max(vllm:kv_cache_usage_perc{namespace="week7",service="vllm-chat"})
sum by (model, outcome) (increase(week7_requests_total{namespace="week7"}[30m]))
```

**No result is not zero.** It means nothing is being scraped. Compare the labels with
[servicemonitors.yaml](../../monitoring/servicemonitors.yaml). Just installed it? Prometheus took 3 minutes to load it
on kind.

## The queue alert

[ChatQueueSustained](../../monitoring/queue-rule.yaml) fires when more than 5 `chat` calls have been waiting for 2
minutes. It is tested with `promtool`, and on kind it fired 134 s into a steady queue. Nothing installs it yet.

2 minutes is a first guess. In the rehearsal a node alone took 93 s, so expect the alert during a normal scale-out. It
can't tell you that the metric is missing. `up` can.

## When it's over

Write down when the new replica finished its first answer, and how many calls were lost, not just when the pods were
Ready. If the evidence has holes, say so. **Never repeat a live Spot interruption to clear up an unclear one**: see
[Spot](../spot.md).
