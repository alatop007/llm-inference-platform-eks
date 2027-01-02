# How many requests at once can a T4 serve?

Measured 2026-12-27 on a Kaggle Tesla T4: Qwen2.5-1.5B-Instruct in fp16, vLLM 0.35.0, 4,096-token
context, client on the same machine. The targets are p95 time to first token (TTFT) under 1,500 ms
and p95 gap between tokens (ITL) under 60 ms.

**8 at once passed both times. 16 is on the line: it missed twice and passed once.**

| At once | p95 TTFT ms, each run | p95 ITL ms | Output tok/s | Requests inside both targets |
|---:|---|---|---|---|
| 1 | 152, 126 | 30, 16 | 39, 60 | 100, 100 of 100 |
| 4 | 451, 456 | 18, 18 | 209, 206 | 100, 100 |
| 8 | 854, 837 | 21, 21 | 334, 335 | 100, 100 |
| 16 | **1,543**, **1,557**, 1,455 | 28, 27, 25 | 471, 480, 513 | 94, 94, 98 |

Each run is 100 prompts of 512 random tokens with 256 tokens out, after three warm-up calls. No
request failed. "At once" is a cap on open calls, not a rate per second.

## What it means

- **The first token is the limit.** Its p95 goes from 126 ms at 1 to about 1,500 ms at 16. The p95 token gap
  was 30.13 ms in the worst run, half its target. That is a percentile: the longest single gap was 448 ms,
  at 16.
- **Memory is not.** The KV cache peaked at 3.5% full.
- **GPU utilization can't tell these rows apart.** Its median was 100% at 1, 4, 8 and 16 at once
  ([t4-gpu.csv](wk7/t4-gpu.csv), the seven runs that have a GPU log). So it
  [doesn't drive the autoscaler](../docs/decisions/002-autoscaling.md).
- **The card was at its power limit in every clock sample.** The pass at 16 ran on a cooler card at
  1,335 MHz, the miss with a clock log at 1,155 MHz. That fits, but three runs do not prove it.
- The first run at 1 was a third slower than the second. It has no clock log and I can't explain it.

## Repeated prompts gave a false pass

The first script sent the same 100 prompts at every load, so vLLM answered from its prefix cache and
16 at once measured 392 ms. With new prompts it is 1,455 to 1,557 ms. `kaggle/week7.py` now uses new
prompts for each load and stops if more than 5% of their tokens came from the cache. The three
affected rows are marked `warm` in the CSV and left out above.

## Limits

Random prompts of one length, not real chats. Real traffic that shares a system prompt would hit the
cache and start faster. One card type, two or three runs per load.

## Reproduce

On a machine with a T4 and `vllm==0.35.0`:

```bash
python kaggle/week7.py t4 989aa7980e4cf806f80c7fef2b1adb7bc71aa306 t4-3 --caps 4 8 16
```

Every run: [wk7-serving.csv](wk7-serving.csv). Raw files: [wk7/](wk7/), with generated text removed and
timings rounded to 10 µs. `t4-1` and `t4-2` used the first script. `t4-4` never started: the port was
still held by the server before it.
