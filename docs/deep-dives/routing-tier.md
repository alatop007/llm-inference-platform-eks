# Routing above vLLM

vLLM keeps the work it did on a prompt (the KV cache) and skips it when the next prompt starts with the
same text. With several replicas, only the one that saw the text can skip it. So the router matters.

Measured 2027-01-01 on two Kaggle T4s: Qwen2.5-1.5B-Instruct in fp16, vLLM 0.35.0, one server per GPU,
llm-d router v1.1.0. Two runs, 5,130 calls, none failed. Times are time to first token (TTFT).

## What the prefix cache saves

One GPU, a shared 2,000-token system prompt, a new question each time. Median of each of four passes:

| Calls at once | Cache off | Cache on |
|---:|---:|---:|
| 1 | 875 to 985 ms | 92 to 94 ms |
| 8 | 3,681 to 3,814 ms | 394 to 454 ms |

It is on by default. Turn it off with `--no-enable-prefix-caching`. It only helps with reading the prompt:
each new token costs the same.

## What routing to it saves

64 conversations of 4 turns, each with its own 2,000-token document, 16 at once over both GPUs,
`--max-num-seqs 8`. "Open calls" is the default policy with one change: the router counts the calls it has
open itself (`active-request-scorer`) instead of reading vLLM's queue (`queue-scorer`).

| | Random, 4 passes | Default, 4 passes | Open calls, 2 passes |
|---|---:|---:|---:|
| Prompt tokens from cache | 51 to 53% | 73 to 75% | 75, 74% |
| p50, turns 2 to 4 | 1,153 to 1,340 ms | 237 to 353 ms | 248, 250 ms |
| p95, turns 2 to 4 | 4,867 to 6,297 ms | 1,042 to 2,502 ms | 362, 1,027 ms |
| **p95, every call** | 5,337 to 6,744 ms | 5,840 to 7,304 ms | 5,712, 5,795 ms |
| Longest wait | 7.8 to 12.0 s | 8.9 to 15.7 s | 7.8, 7.9 s |
| Whole pass | 101 to 106 s | 67 to 75 s | 67, 69 s |

**Follow-up turns start about four times sooner and the work finishes about 30% sooner. p95 over every call
does not improve with any policy.**

Why not: p95 here is set by the slowest 13 of 256 calls. In all six cache-aware passes those 13 were first
turns, which no server has seen. With random, 6 to 10 of them were. Faster follow-ups leave that group alone.

What a first turn has to wait for is my estimate, not a measured bound. Reading one new prompt alone took
about 0.95 s. 16 at once over two GPUs is 8 each, so if they are read one after another the last waits about
7.6 s. The longest waits were 7.8 s and up, which fits. Shorter prompts, fewer at once or more GPUs should
lower it. I didn't test those.

Routing can make it worse. In one default pass 16 new conversations arrived within 0.6 s and all went to the
same GPU: 13 calls waiting there, none on the other, and a longest wait of 15.7 s. Counting open calls kept
the longest wait at 7.8 and 7.9 s, next to the 7.6 s estimate.

## Where the default policy fails: one shared prompt

Everyone sends the same system prompt, 16 at once, 161 calls. Two passes for random and default, one for
open calls.

| | Calls per GPU | p50 | p95 |
|---|---:|---:|---:|
| Random, no cap | 75/86, 73/88 | 218, 186 ms | 701, 1,090 ms |
| Default, no cap | **0/161, 0/161** | 801, 543 ms | 893, 918 ms |
| Open calls, no cap | 80/81 | 426 ms | 1,076 ms |
| Random, `--max-num-seqs 8` | 81/80, 72/89 | 283, 316 ms | 1,592, 1,451 ms |
| Default, `--max-num-seqs 8` | 75/86, 70/91 | 261, 265 ms | 1,460, 2,147 ms |
| Open calls, `--max-num-seqs 8` | 80/81 | 464 ms | 1,027 ms |

Without a cap the default policy left one GPU idle, both times. The server that saw the prompt first always
scores best, and the router only gives up on it when 5 calls are waiting there. Uncapped vLLM takes
everything in and reports 0 waiting.

Counting open calls uses both GPUs with or without the cap. Random still has a better median here: when
every server has the prompt, there is nothing for a clever router to find.

## How the router picks (default policy)

1. Drop servers with 5 or more calls waiting, a KV cache 80% full, or metrics older than 200 ms.
2. Score the rest: shortest queue (weight 2), free KV cache (2), share of this prompt it was sent before (3).
3. Highest score wins.

What it knows about each cache is a guess from its own past choices. A wrong guess costs time, not
correctness.

## Two servers flatter random

After `k` earlier turns spread at random over `N` servers, the next one finds its cache with probability
`1 - (1 - 1/N)^k`. For turn 2 that is 50% with 2 servers and 5% with 20. Over turns 2 to 4 the formula gives
71% for two servers, and the four passes measured 68 to 71%. At 20 it gives 10%.

## Prefill and decode on separate servers

Prefill reads the whole prompt at once and is limited by compute. Decode writes one token at a time and is
limited by memory bandwidth. On one server they get in each other's way: a long prompt makes other people's
answers stutter. Splitting them fixes that and adds a transfer of the KV cache.

For Llama-3.1-8B that is 128 KiB per token, so 8,000 tokens is 1.05 GB: 0.84 s at 10 Gbit/s, 84 ms at 100.
Worth it for long prompts, big models and fast networks. Calculated, not run.

## What I would do with 20 replicas

- Cache-aware routing, with the router counting its own open calls.
- Cap each vLLM at what its latency target allows, and refuse work when the queue is full. Autoscaling on
  queue depth needs the cap too.
- Size the fleet for new prompts per second. Each one has to be read once, whichever server gets it.
- Watch calls per replica next to the cached share. A high cached share can mean one overloaded server.
- Keep random as the baseline, and compare p95 over every call, first turns included.

## Limits

Made-up prompts, one small model, two GPUs in one machine, client on the same machine. Open calls has two
passes at most.

Not proved: a burst goes to one server because the queue the router reads is older than the burst. The
higher median of open calls on the shared prompt may come from my load: every answer is 64 tokens and a new
call starts when one ends, so evenly spread calls fall into step. Real traffic does not.

## Reproduce

```bash
make kaggle-routing
```

Numbers: [wk9-routing.csv](../../benchmarks/wk9-routing.csv). Every call: [wk9/](../../benchmarks/wk9/) and
[wk9b/](../../benchmarks/wk9b/). `cached_pct` is 0.0 in the `cache-off` rows because caching was off, not
because lookups missed. Later runs leave it blank and say why, and keep each engine's raw counters.
On Kubernetes, with simulated engines: [lab/routing/](../../lab/routing/). There the default policy had 73% of
prompt tokens cached and random 51%, and a third replica got calls in its first run.
