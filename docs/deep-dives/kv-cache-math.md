# KV-cache sizing and batching saturation

First-principles concurrency math for vLLM, checked against real logs on two Turing GPUs
(a laptop MX450 and a Kaggle Tesla T4), plus a `--max-num-seqs` saturation sweep.

Pinned engine for all measurements: **vLLM 0.35.0**, `TransformersForCausalLM` modeling
backend, `TRITON_ATTN` attention (compute capability 7.5; FlashAttention 2 needs 8.0+).

## 1. The formula

Every active token keeps a Key and a Value vector at every layer:

```text
KV bytes per token = 2 * n_layers * n_kv_heads * head_dim * dtype_bytes
```

- `2`: one K and one V tensor.
- `n_layers`: `num_hidden_layers` in `config.json`.
- `n_kv_heads`: `num_key_value_heads` (not `num_attention_heads`). With grouped-query
  attention (GQA), multiple query heads share one KV head. Parameter count sizes the
  weights; KV heads size concurrency.
- `head_dim`: `head_dim` if present, else `hidden_size / num_attention_heads`.
- `dtype_bytes`: bytes per KV element (`2` for fp16/bf16, `1` for fp8/int8). Weight
  quantization (AWQ/GPTQ) shrinks the weights and does **not** change KV cache precision.

Classic VRAM budget:

```text
KV memory  = usable_vram * utilization - weights - overhead
KV tokens  = KV memory / KV bytes per token
full seqs  = KV tokens / max_model_len
```

Three traps that each change the answer by a full sequence or more:
1. **Using `num_attention_heads` instead of `num_key_value_heads`** (4x error on Llama-3.1-8B: 512 KiB vs 128 KiB).
2. **Mixing GB and GiB:** `8.03B * 2 B = 16.06 GB = 14.96 GiB`, not 16 GiB.
3. **Trusting the card's label instead of CUDA:** a "16 GB" T4 reports 15,360 MiB in `nvidia-smi` and **14.56 GiB** (14.41 GiB free) to CUDA on Kaggle. A "2 GB" MX450 exposes **1.64 GiB** (1,681 MiB).

## 2. The interview baseline: Llama-3.1-8B fp16 on an A10G (24 GiB)

- Shape: `32` layers, `8` KV heads (32 attention heads), `head_dim = 4096 / 32 = 128`, fp16 KV (`2` B).
- KV per token: `2 * 32 * 8 * 128 * 2 = 131,072 B = 128 KiB` -> **1 GiB per 8,192-token sequence**.
- Weights: `8.03B * 2 B = 16.06 GB = 14.96 GiB`.
- Overhead (CUDA context, activations, CUDA graphs): assume `1.5 GiB`.

| Utilization | Budget | Left for KV | Full 8k sequences |
|---|---|---|---|
| `1.00` | 24.00 GiB | 7.54 GiB | **7** |
| `0.90` | 21.60 GiB | 5.14 GiB | **5** |

Rule of thumb: **about 6 full 8k sequences** (5 to 7 depending on reserved headroom). Real
chat serves far more concurrent users because PagedAttention allocates fixed-size blocks
(64 tokens on the T4, see section 4) on demand rather than reserving `max_model_len` up front.

## 3. Paper budget vs real vLLM 0.35.0 logs

### Card A: Kaggle Tesla T4, Llama-3.1-8B-Instruct AWQ-INT4

Model: `hugging-quants/Meta-Llama-3.1-8B-Instruct-AWQ-INT4` (5,727,938,576 B safetensors = 5.33 GiB).
Backends logged: `TransformersForCausalLM`, `TRITON_ATTN` (32 layers), `MarlinLinearKernel`
(128 quantized linear layers). Flags: `--dtype half --max-model-len 8192
--gpu-memory-utilization 0.90 --max-num-seqs 8`, CUDA graphs on. Raw log:
[`benchmarks/wk5/seqs-8.log`](../../benchmarks/wk5/seqs-8.log).

| Metric | Paper prediction | Measured | Delta |
|---|---|---|---|
| Card / 0.90 budget | 15.00 GiB / 13.50 GiB | 14.56 GiB / 13.11 GiB | -0.39 GiB usable |
| Weights | 5.33 GiB | 5.35 GiB | +0.02 GiB |
| Overhead (non-torch + activation + graphs) | 1.50 GiB | 1.10 GiB (`0.06 + 1.00 + 0.04`) | -0.40 GiB |
| KV cache | 54,603 tokens (6.67x) | **54,272 tokens (6.62x)** | -331 tokens (-0.6%) |
| Full 8k sequences | **6** | **6** | exact match |

The paper number landed within 0.6%, but by luck: the card gave 0.39 GiB less than the label
and the overhead guess was 0.40 GiB too high, and the two cancelled. `--gpu-memory-utilization
0.90` also left about 1.2 GiB unused: vLLM's own message says 7.82 GiB of KV cache (about
64,000 tokens, 7.8 full 8k sequences) would fit the card, against the 6.62 GiB it used.

### Card B: Laptop MX450, Qwen2.5-0.5B-Instruct

Model: `Qwen/Qwen2.5-0.5B-Instruct` (988,097,824 B = 942 MiB, `24` layers, `2` KV heads,
`head_dim = 64` -> `12 KiB/token`). Default flags OOM during CUDA graph capture and then
leave 0 cache blocks due to the 256-sequence sampler buffer.

Working flags:
`--dtype half --max-model-len 2048 --enforce-eager --max-num-seqs 16 --max-num-batched-tokens 1024 --kv-cache-memory-bytes 350000000`

| Metric | Paper prediction | Measured |
|---|---|---|
| Weights | 942 MiB | 0.92 GiB (942 MiB) |
| Usable VRAM | 1,800 MiB | 1.64 GiB (1,681 of 2,048 MiB) |
| Overhead | 450 MiB | ~290 MiB (`0.25` GiB non-torch + `0.03` GiB activations) |
| KV cache | 34,788 tokens (16.99x) | **28,480 tokens (13.91x)** (vLLM ceiling: 30,788 tokens) |

Redoing the classic budget with real inputs (`1,681 - 942 - 290 = 449 MiB`) gives ~38,300
tokens. The arithmetic held; the initial hardware assumptions were wrong.

## 4. What `--max-num-seqs` and CUDA graphs cost in KV cache (Kaggle T4)

Same flags as Card A, only the cap or the graphs change. Raw logs: `benchmarks/wk5/seqs-{8,32,128}.log`
(session A) and `benchmarks/wk5b/{seqs-16,default,eager}.log` (session B).

| Run | Peak activation | CUDAGraph memory | KV tokens | Concurrency @ 8k |
|---|---|---|---|---|
| `--max-num-seqs 8` | 1.00 GiB | 0.04 GiB | 54,272 | 6.62x |
| `--max-num-seqs 16` | 0.99 GiB | 0.08 GiB | 54,272 | 6.62x |
| `--max-num-seqs 32` | 0.99 GiB | 0.10 GiB | 53,760 | 6.56x |
| `--max-num-seqs 128` | 0.98 GiB | 0.34 GiB | 51,200 | 6.25x |
| default cap | 0.98 GiB | 0.51 GiB | 49,664 | 6.06x |
| default cap, `--enforce-eager` | 0.20 GiB | 0.00 GiB | 57,344 | 7.00x |

Block size is 64 tokens here (848 blocks hold 54,272).

Peak activation barely moves with the cap. CUDA graph memory does: 0.04 GiB at 8, 0.51 GiB at
the default, a loss of 4,608 tokens (8.5%). The log never prints the default cap, but its graph
list tops out at 512, which is twice the cap in every other run, so it is at least 256.

`--enforce-eager` gives back 7,680 tokens over the default (+15.5%, 0.94 GiB). The log shows the
graph pool gone (0.51 GiB) and peak activation down from 0.98 to 0.20 GiB. Those add to 1.29 GiB,
more than the 0.94 GiB the cache grew, and I did not chase the rest. Eager was nearly free in the
sweep below: at 128 concurrent requests output throughput fell 3.4% (273.5 to 264.2 tok/s) and
TPOT p50 rose 3.2% (311.6 to 321.6 ms). Eager at low concurrency, where launch overhead is a
bigger share of each step, was not measured. Nothing was preempted in any run.

## 5. `--max-num-seqs` saturation sweep (Kaggle T4)

Workload: `vllm bench serve` with `--dataset-name random --random-input-len 256 --random-output-len 128 --num-prompts 128 --max-concurrency 128`, all 128 requests at once, 0 failed.
Raw results: [`benchmarks/wk5-batching.csv`](../../benchmarks/wk5-batching.csv), `benchmarks/wk5/seqs-*.json` and `benchmarks/wk5b/*.json`.
Plot: [`benchmarks/wk5-batching.png`](../../benchmarks/wk5-batching.png).

Rows `8`, `32` and `128` ran in one notebook session, `16` and `default` in a second, an
API-pushed kernel (`benchmarks/wk5b/provenance.txt`: T4, driver 580.178.04, Python 3.13.16,
torch 2.14.0, vLLM 0.35.0). Same card and flags, one run each, so a gap of a few percent between
neighbours (`128` to `default`) is not a finding.

Peak simultaneous tokens (`128 * 384 = 49,152`) stayed below every run's KV budget, so this
measures batching and compute saturation, not cache pressure.

| `--max-num-seqs` | Output tok/s | TTFT p50 / p95 | ITL p95 | TPOT p50 / p95 | Per-user decode (p50) | E2EL p95 |
|---|---|---|---|---|---|---|
| `8` | 158.70 | 51.5 s / 98.3 s | **37.5 ms** | 35.1 / 46.0 ms | ~28.5 tok/s | 103.2 s |
| `16` | 208.55 (+31%) | 40.0 s / 72.6 s | **49.8 ms** | 56.3 / 65.0 ms | ~17.8 tok/s | 78.5 s |
| `32` | 231.72 (+11%) | 33.7 s / 61.0 s | 81.9 ms | 101.6 / 115.3 ms | ~9.8 tok/s | 70.7 s |
| `128` | 258.49 (+12%) | 20.8 s / 33.8 s | 1,615 ms | 329.3 / 413.6 ms | ~3.0 tok/s | 63.3 s |
| default | 273.47 (+6%) | 19.6 s / 31.6 s | 1,524 ms | 311.6 / 390.4 ms | ~3.2 tok/s | 59.9 s |

### What the curve says

1. **The knee is at 16.** The first doubling (`8 -> 16`) adds 31%. The next (`16 -> 32`) adds
   11%, and a further 4x (`32 -> 128`) adds 12%, consistent with int4 decode on the T4 moving
   from memory-bandwidth-bound toward compute-bound. `16` delivers 76% of the best throughput
   seen (the default's 273.5 tok/s), `32` delivers 85%.
2. **Queueing delay vs decode speed.** All 128 requests arrived at once. At `8`, up to 120
   sat waiting (`TTFT p95 = 98.3 s`), while an admitted request decoded 128 tokens in about
   4.5 s. At `128` requests start sooner but per-user streaming falls about 9x to ~3 tok/s.
   ITL p95 goes up 20x between `32` and `128` while the p50 only triples: a tail, not a shift.
3. **Sizing.**
   - For an interactive chat SLO of `p95 ITL < 60 ms`, `8` and `16` meet it and `32` does not.
     `16` is the largest cap that does, and it gives +31% over `8`. By TPOT p95 only `8` meets
     60 ms (46.0 ms, against 65.0 ms at `16`), so write the metric into the SLO before choosing
     the cap. Scale out replicas via KEDA on `vllm:num_requests_waiting` (and
     `vllm:kv_cache_usage_perc`) rather than overloading one GPU.
   - No setting meets a 1.5 s TTFT under this burst: even the best p50 is 19.6 s. One replica
     cannot serve 128 simultaneous requests, and that is the autoscaling case.
