# 002: scale on the queue and the KV cache, not GPU utilization

**Accepted.** Written 2027-01-02. KEDA feeds two vLLM metrics to a normal HPA: requests waiting (over 5) and KV cache
use (over 85%). One replica, two at most, 8 running requests each.

## Problem

GPU utilization is the usual signal, and here it says nothing. One T4, Qwen2.5-1.5B, `nvidia-smi` every 5 s:

| Requests at once | GPU utilization, median | p95 first token | Target of 1,500 ms |
|---:|---:|---:|---|
| 1 | 100% | 126 ms | met |
| 4 | 100% | 451, 456 ms | met |
| 8 | 100% | 854, 837 ms | met |
| 16 | 100% | 1,557, 1,455 ms | missed, met |

It counts the time the GPU was doing anything, not how much more it could do. An HPA with an 80% target would ask for a
second replica for a single user, and would see the same number when 16 were too many. That is arithmetic from this
table. I didn't run that HPA. Readings: [t4-gpu.csv](../../benchmarks/wk7/t4-gpu.csv), for the runs that have them.

## Why the queue needs a cap

Uncapped, vLLM starts everything and nothing waits. 24 requests at once, [on a CPU](../autoscaling.md):

| | No cap | `--max-num-seqs 8` |
|---|---:|---:|
| Running / waiting | 24 / 0 | 8 / 16 |
| p95 first token | 13 s | 85 s |

With the cap, KEDA asked for a second replica 4 s after the queue appeared. But that node had no room for it, and the
first token got much slower. **The cap makes the pressure visible. It doesn't add capacity.** The chart refuses to
autoscale without one.

The KV cache trigger is for a few long chats that fill the cache while nobody waits. It hasn't fired in a test yet.

## What it costs

- It reacts after people are already waiting.
- Requests queued in the first replica stay there. The second only helps new ones.
- A short burst can be over before a new GPU is ready.

**Look again if** the first wave keeps missing the target. Then the answer is a spare replica or turning requests away,
not a better metric.
