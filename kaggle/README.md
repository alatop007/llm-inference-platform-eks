# Kaggle T4 runs

Free datacenter GPU for the vLLM work that does not fit the 2 GB laptop card. Kaggle gives 30 GPU-hrs/week.

`make kaggle-sweep` runs the Week 5 follow-up: Llama-3.1-8B AWQ-INT4 on vLLM 0.35.0 with the three
cases the first sweep did not keep, so the KV-cache and batching write-up has measured numbers
instead of "not measured":

| Run | Flags added to the base set | Question |
|---|---|---|
| `default` | none | what does the stock `--max-num-seqs` cost in KV tokens? |
| `eager` | `--enforce-eager` | how many tokens do CUDA graphs cost, and what does decode pay without them? |
| `seqs-16` | `--max-num-seqs 16` | does 16 meet `p95 ITL < 60 ms`, the gap between 8 and 32? |

Base set, same as the first sweep: `--dtype half --max-model-len 8192 --gpu-memory-utilization 0.90`.
Load: `vllm bench serve`, random 256 in / 128 out, 128 prompts, concurrency 128.

## Run it

```bash
make kaggle-sweep
```

Renders `kernel-metadata.json.tmpl` with your username (from `~/.kaggle/kaggle.json`, or
`KAGGLE_USER`), pushes a private kernel, polls every 30 s and fetches the output. Expect about 11
minutes (2026-12-12: install 1, then 4, 2 and 3 for the runs; the first downloads the model).

Setup is the same as `gpu-sre-toolkit/kaggle`: an API token at kaggle.com/settings, `chmod 600`,
and a phone-verified account for GPU quota.

## Getting a T4

A kernel pushed with only `enable_gpu` was assigned a **P100** both times in the toolkit repo,
and vLLM 0.35.0 refuses compute capability 6.0. This script passes `--accelerator NvidiaTeslaT4`
(override with `KAGGLE_ACCELERATOR`), and the first push got a Tesla T4. `sweep.py` still checks
`nvidia-smi` first and exits with `need a T4, got ...` before installing anything, so a wrong card
costs about a minute of quota. If that happens, paste the cells of `sweep.py` into a notebook with
"GPU T4 x2" selected instead.

## Output

Lands in `kaggle/out/` (gitignored, copy what you keep to `benchmarks/wk5b/`):

- `wk5b-runs.csv`: one row per run, KV tokens and memory split from the log, latency from the bench.
- `<run>.log`, `<run>.json`: the raw vLLM log and bench result. Numbers in docs come from these.
- `provenance.txt`: card, driver, vLLM and torch versions.
- `llm-wk5-sweep.txt`: the kernel's own console log.

A run that fails to start is kept as a `failed` row with its log. That is a result too.
