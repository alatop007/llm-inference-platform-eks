# Quantization: choose by GPU, latency budget and quality

Reject unusable output first, then check latency, then compare throughput within the memory budget.
The fastest token stream on its own picks the wrong answer.

Measured numbers: [the T4 benchmark](../../benchmarks/wk6-quant.md), Qwen2.5-3B-Instruct,
512 tokens in and 256 out, latency target p95 TTFT under 1.5 s.

## The formats

- **FP16:** two bytes a weight. 5.78 GiB of weights here. The comparison point, not an answer key:
  it fails some of the 30 prompts too.
- **AWQ and GPTQ int4:** four-bit linear weights, 16-bit activations. 1.94 GiB, 61% more KV tokens,
  about 3x fp16 with one request and 1.5x with 16.
- **FP8:** eight-bit floating point. W8A8 (weights and activations) needs Ada or newer. Turing and
  Ampere run it weight-only, W8A16.

## Matrix

| GPU | Latency-sensitive chat | Throughput, batch | Code, quality-critical |
|---|---|---|---|
| T4 (Turing), **measured** | All four under 1.5 s p95 TTFT at concurrency 1, none at 16 | GPTQ 430, AWQ 428, fp16 287 tok/s at 16 | Test against fp16: int4 lost 2 (GPTQ) and 3 (AWQ) of 10 code answers |
| A10G, A100 (Ampere), *docs only* | Try AWQ or GPTQ against BF16 | Int4, sweep the batch size | BF16 first |
| L4 (Ada), *docs only* | Try FP8 W8A8 | Compare FP8 with int4 at target load | BF16 until code tests match |
| H100 (Hopper), *docs only* | FP8 W8A8 against BF16 | FP8 under sustained load | BF16 until code tests match |

The three *docs only* rows are experiments to run, not results.

**Do not use this FP8 checkpoint on a T4.** It loaded, served and benchmarked without an error, and
answered all 30 prompts with `lock` repeated. vLLM's docs say Turing runs FP8 on the Marlin kernel.
This run selected `HummingFP8ScaledMMLinearKernel` under the Transformers backend. That difference
is a lead, not a confirmed cause. `/health` and a latency SLO both pass on it, so add a generation
check.

## Tensor or pipeline parallelism

- One GPU if the model fits. A 3B on a T4 does.
- **TP** splits every layer across GPUs in one node. Needed once weights exceed one GPU. Sizing for
  Llama-3.1-70B fp16 on H100s with 79 GiB usable (paper, not run): TP 2 is the first that fits, with
  about 9 full 8k requests. TP 4 gives about 70, because every GPU past the weights is mostly KV cache.
- **PP** puts whole layers on each GPU and passes activations on. Use it across nodes: TP 8 inside
  each node, PP 2 between two. TP's per-layer all-reduces would otherwise cross the network.
- For a small model over PCIe, TP can be slower than one GPU. Not measured here.

## Decision

GPTQ took output from 287 to 430 tok/s at concurrency 16 on a T4, but p95 TTFT was 2.34 s against a
1.5 s target, so I would not sign off that load. With code in the traffic, I would test GPTQ against
fp16 on real prompts before switching. Concurrency 4 and 8 are the next runs.

vLLM docs, read 14 December 2026:
[hardware](https://docs.vllm.ai/en/stable/features/quantization/) ·
[FP8](https://docs.vllm.ai/en/stable/features/quantization/llm_compressor/fp8/) ·
[parallelism](https://docs.vllm.ai/en/stable/serving/parallelism_scaling/)
