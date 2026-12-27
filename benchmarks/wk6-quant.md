# Qwen2.5-3B quantization on a T4

## Method

Kaggle Tesla T4, driver 580.178.04, vLLM 0.35.0, torch 2.14.0, `--dtype half --max-model-len 4096`,
2026-12-12. `vllm bench serve` with random 512 in / 256 out, concurrency 1 (20 prompts) and 16
(200 prompts). Quality: 30 prompts, one at a time, temperature 0, plus an FP16 repeat.
`make kaggle-quant` reproduces the Kaggle part, not the local code tests.
See `quality/grades.csv` for recorded outcomes, not a full execution log. Raw files: `wk6/`, `quality/out/`.

## Results

| Variant | Weights in GPU | KV tokens | tok/s at 1 | tok/s at 16 | TTFT p95 at 16 | Answers worse than fp16 |
|---|---|---|---|---|---|---|
| fp16 | 5.78 GiB | 182,272 | 22.8 | 287 | 2.31 s | baseline |
| AWQ int4 | 1.94 GiB | 292,864 | 69.3 | 428 | 2.36 s | 6 of 30 |
| GPTQ int4 | 1.94 GiB | 292,864 | 70.8 | 430 | 2.34 s | 6 of 30 |
| FP8 dynamic | 3.22 GiB | 256,000 | 52.7 | 391 | 2.11 s | **30 of 30, unusable** |

![tok/s per variant](wk6-quant.png)

## What it means

- **Int4's lead halves under load:** 3.0x fp16 (AWQ) and 3.1x (GPTQ) at concurrency 1, 1.5x at 16.
- **No variant met the 1.5 s p95 TTFT target at concurrency 16:** fp16 2.31 s, AWQ 2.36 s,
  GPTQ 2.34 s, FP8 2.11 s (fp16, AWQ and GPTQ are within 51 ms of each other).
- **Int4 buys memory and reaches 44 to 46% of the P3 ceiling:** weights down 66%, KV capacity up 61%.
- **Linear kernels (Transformers backend, `TRITON_ATTN`):** unquantized fp16
  (`unquantized [w=float16]`), Marlin (`MarlinLinearKernel`) for both int4 variants, and Humming
  (`HummingFP8ScaledMMLinearKernel`) for FP8.
- **AWQ and GPTQ each loaded 1.94 GiB.** AWQ was 619 MB larger on disk. The measured
  allocations are consistent with not retaining a duplicate embedding, not proof of loader behaviour.
- **Int4 versus FP16:** Both changed all ten code answers.
  AWQ: 6/30 worse (5 wrong, 1 slightly worse); 3/10 code regressions (2 wrong, 1 slightly worse).
  GPTQ: 6/30 worse (2 wrong, 4 slightly worse); 2/10 code regressions (0 wrong, 2 slightly worse).
  Zero additional wrong code answers does not mean all GPTQ code worked.
  FP16 and AWQ both failed `reason-07`. AWQ's additional false MiB definition counts as wrong.
- **FP8 repeated `lock` on all 30 prompts on this setup; the cause is unknown.** It loaded and
  benchmarked with no errors, so health checks and latency SLOs would miss it.

## Quality, read with care

- Zero repeat differences were observed between the two fp16 runs (0 of 30); that shows no
  repeat noise in that pass, not proof that quantization caused every difference.
- "Worse" means worse than fp16 on that prompt. Shared failures (fp16 also fails `code-02`,
  `code-03`, `code-09`, `code-08` 256.0.0.1 rejection, and bloops) are excluded: `quality/grades.csv`.
- Hits at the 256-token cap, out of 30: FP16 11, repeat 11, AWQ 9, GPTQ 8, FP8 30.
  A complete function can precede a truncated explanation.

## Also seen

20 of the 200 prompts at concurrency 16 had already run at concurrency 1 on the same server, so the
prefix cache helped the start of each run. Every variant got the same help, and it can only make the
numbers at 16 look better.

The fp16 rerun reported 186,368 KV tokens against 182,272, a 2% swing with identical flags.
