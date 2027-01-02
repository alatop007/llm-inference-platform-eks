# 001: vLLM as the serving engine

**Accepted.** Written 2027-01-02, after the T4 and kind experiments. I compared the options on paper, not in a benchmark.

## Problem

When a first token is slow I want to know why: the request waited, it had a long new prompt, or it went to the wrong
replica. That takes one engine I can measure all the way through, on hardware I can get for free.

## Options

| | Why not |
|---|---|
| **vLLM** | chosen |
| Ray Serve | not an engine. Its LLM support runs vLLM or SGLang underneath and adds a scheduler on top of Kubernetes. Worth it for pipelines of several models, and I have one model per Service |
| SGLang | the closest alternative. I haven't tried it, so I can't say it is worse. vLLM already ran on all my hardware |
| TGI | its repository is archived, and its README recommends vLLM and SGLang instead |
| Triton | a server that hosts engines, vLLM among them. Another layer, like Ray |

## Why vLLM

- **It runs on everything I have:** a T4, a 2 GB laptop GPU and a plain CPU. The same chart runs on kind without a GPU
  and gives real answers.
- **It reports what I need to scale on:** requests waiting, requests running and KV cache use.
- **It can drain.** With `--shutdown-timeout 90`, [5 of 5 running answers](../../benchmarks/wk7-drain.md) survived their
  pod being deleted.

## What it costs

- **Everything depends on its metric names.** They change: `vllm:gpu_cache_usage_perc` is now
  `vllm:kv_cache_usage_perc`, and KEDA reads a missing metric as 0 unless told otherwise. So the version is pinned.
- **The defaults chase throughput.** The default cap gave [273 tok/s, against 159 at 8](../deep-dives/kv-cache-math.md), and on
  the 1.5B model 16 at once [missed the first-token target in 2 of 3 runs](../../benchmarks/wk7-serving.md).

Before an upgrade, check a known answer, a whole stream, the metric names and the same load test.

**Look again if** a pipeline needs several models in one request, or another engine, SGLang first, wins the same test
with the same answers.
