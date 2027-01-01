# Routing above vLLM

vLLM keeps the work it did on a prompt (the KV cache) and skips it when the next prompt starts with the
same text. With several replicas, only the one that saw the text can skip it. So the router matters.

Measured 2027-01-01 on two Kaggle T4s: Qwen2.5-1.5B-Instruct in fp16, vLLM 0.35.0, one server per GPU,
llm-d router v1.1.0. 0 of 2,148 calls failed.

## What the prefix cache saves

One GPU, a shared 2,000-token system prompt, a new question each time. Median time to first token (TTFT),
two runs each:

| Calls at once | Cache off | Cache on |
|---:|---:|---:|
| 1 | 875, 959 ms | 92, 92 ms |
| 8 | 3,681, 3,730 ms | 435, 394 ms |

It is on by default. Turn it off with `--no-enable-prefix-caching`. It only helps with reading the prompt:
each new token costs the same.

## What routing to it saves

64 conversations of 4 turns, each with its own 2,000-token document, 16 at once over both GPUs.
`--max-num-seqs 8`.

| | Random | llm-d default |
|---|---:|---:|
| Prompt tokens from cache | 52%, 53% | 73%, 75% |
| TTFT p50, turns 2 to 4 | 1,291, 1,340 ms | 353, 301 ms |
| TTFT p95, turns 2 to 4 | 5,610, 6,201 ms | 2,502, 1,990 ms |
| TTFT p50, turn 1 | 2,717, 2,894 ms | 3,884, 3,915 ms |
| **TTFT p95, every call** | 6,091, 6,744 ms | 7,304, 6,574 ms |
| Whole run | 101, 106 s | 75, 69 s |

**Follow-up turns start about four times sooner and the work finishes about 30% sooner. The slowest 5% of
all calls get nothing from it.** Those are first turns, and the default policy makes them slower. In one run
16 new conversations arrived within 0.6 s and all went to the same GPU: 13 calls waiting there, none on the
other. The last one waited 15.7 s.

Neither policy meets the 1.5 s p95 target in [slo.md](../slo.md) with prompts this long.

## Where the default policy fails: one shared prompt

Everyone sends the same system prompt, 16 at once, 161 calls. One run each.

| | Calls per GPU | TTFT p50 | TTFT p95 |
|---|---:|---:|---:|
| Default, no cap | **0 / 161** | 801 ms | 893 ms |
| Random, no cap | 75 / 86 | 218 ms | 701 ms |
| Default, `--max-num-seqs 8` | 75 / 86 | 261 ms | 1,460 ms |
| Random, `--max-num-seqs 8` | 81 / 80 | 283 ms | 1,592 ms |

Without a cap the default policy left one GPU idle. The server that saw the prompt first always scores
best, and the router only gives up on it when 5 calls are waiting there. Uncapped vLLM takes everything in
and reports 0 waiting.

The cap makes the router use both GPUs, but calls then wait for a slot and p95 gets worse. Here random
without a cap won.

**Next to test:** the router's `active-request-scorer` counts its own open calls instead of reading vLLM's
queue. With simulated engines it used both servers with and without the cap. Not measured on a GPU yet.

## How the router picks (default policy)

1. Drop servers with 5 or more calls waiting, a KV cache 80% full, or metrics older than 200 ms.
2. Score the rest: shortest queue (weight 2), free KV cache (2), share of this prompt it was sent before (3).
3. Highest score wins.

What it knows about each cache is a guess from its own past choices. A wrong guess costs time, not
correctness.

## Two servers flatter random

After `k` earlier turns spread at random over `N` servers, the next one finds its cache with probability
`1 - (1 - 1/N)^k`. For turn 2 that is 50% with 2 servers and 5% with 20. Over turns 2 to 4 the formula gives
71% for two servers, and the runs measured 70% and 71%. At 20 it gives 10%.

## Prefill and decode on separate servers

Prefill reads the whole prompt at once and is limited by compute. Decode writes one token at a time and is
limited by memory bandwidth. On one server they get in each other's way: a long prompt makes other people's
answers stutter. Splitting them fixes that and adds a transfer of the KV cache.

For Llama-3.1-8B that is 128 KiB per token, so 8,000 tokens is 1.05 GB: 0.84 s at 10 Gbit/s, 84 ms at 100.
Worth it for long prompts, big models and fast networks. Calculated, not run.

## What I would do with 20 replicas

- Cache-aware routing, with the router counting its own open calls once that holds up on real GPUs.
- Cap each vLLM at what its latency target allows, and refuse work when the queue is full.
- Watch calls per replica next to the cached share. A high cached share can mean one overloaded server.
- Keep random as the baseline, and compare p95 over every call, first turns included.

## Limits

Made-up prompts, one small model, two GPUs in one machine, client on the same machine. Two runs per row for
the cache and conversations, one for the shared prompt. Why a burst goes to one server is my reading, not
proved: reading one new prompt takes about 0.95 s, so the queue the router sees is older than the burst.

## Reproduce

```bash
make kaggle-routing
```

Numbers: [wk9-routing.csv](../../benchmarks/wk9-routing.csv). Every call: [wk9/](../../benchmarks/wk9/).
On Kubernetes, with simulated engines: [lab/routing/](../../lab/routing/).
