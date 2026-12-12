# Qwen2.5-3B quantization on a T4

## Method

Kaggle Tesla T4, driver 580.178.04, vLLM 0.35.0, torch 2.14.0, `--dtype half --max-model-len 4096`,
2026-12-12. `vllm bench serve` with random 512 in / 256 out, concurrency 1 (20 prompts) and 16
(200 prompts). Quality: 30 prompts, one at a time, temperature 0. One run per variant.
Reproduce with `make kaggle-quant`. Raw files: `wk6/`, `quality/out/`.

## Results

| Variant | Weights in GPU | KV tokens | tok/s at 1 | tok/s at 16 | TTFT p95 at 16 | Answers worse than fp16 |
|---|---|---|---|---|---|---|
| fp16 | 5.78 GiB | 182,272 | 22.8 | 287 | 2.31 s | baseline |
| AWQ int4 | 1.94 GiB | 292,864 | 69.3 | 428 | 2.36 s | 8 of 30 |
| GPTQ int4 | 1.94 GiB | 292,864 | 70.8 | 430 | 2.34 s | 8 of 30 |
| FP8 dynamic | 3.22 GiB | 256,000 | 52.7 | 391 | 2.11 s | **30 of 30, unusable** |

![tok/s per variant](wk6-quant.png)

## What it means

- **Int4's lead halves under load:** 3.0x fp16 with one sequence, 1.5x at 16. Quote a speedup
  only with its concurrency.
- **Int4 buys memory too:** weights down 66%, KV capacity up 61%.
- **Single-sequence speed reaches 44 to 46% of the bandwidth ceiling** for fp16, AWQ and GPTQ.
- **AWQ did not load its duplicate embeddings:** 1.94 GiB, the same as GPTQ, despite a file
  619 MB bigger. You still download it.
- **Int4 costs quality.** AWQ: 7 wrong, 1 slightly worse. GPTQ: 4 and 4.
- **FP8 is broken on this setup.** It loads, serves and benchmarks without an error, and every
  answer is `lock` repeated. Cause unknown: the log shows the Transformers backend with
  `HummingFP8ScaledMMLinearKernel`. A health check or a latency SLO would not catch this.

## Quality, read with care

- The two fp16 runs gave identical answers to all 30, so every difference is the format.
- "Worse" means worse than fp16 on that prompt. fp16 is itself wrong on some (its duration
  parser raises, it says bloops must be lazzies), and those are not counted against int4.
- 30 prompts, one grader, one pass. AWQ and GPTQ are a tie at this sample size. Grades:
  `quality/grades.csv`.
- Answers are cut at 256 tokens (8 to 11 per variant), so only the visible part is graded.

## Also seen

The fp16 rerun reported 186,368 KV tokens against 182,272, a 2% swing with identical flags.
