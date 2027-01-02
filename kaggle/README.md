# Kaggle T4 runs

Free datacenter GPU for the vLLM work that does not fit the 2 GB laptop card. Kaggle gives 30 GPU-hrs/week.

| Target | Kernel | What it runs | Time |
|---|---|---|---|
| `make kaggle-sweep` | `sweep.py` | Week 5: Llama-3.1-8B AWQ with the default cap, `--enforce-eager` and `--max-num-seqs 16` | ~11 min |
| `make kaggle-quant` | `quant.py` | Week 6: Qwen2.5-3B in fp16 (twice), AWQ, GPTQ and FP8; 30 quality prompts, then `vllm bench serve` at concurrency 1 and 16 | ~40 min |
| `make kaggle-routing` | `week9.py` | Week 9: prefix cache off and on, then one vLLM per T4 behind the llm-d router: random picks, its default policy, and one that counts open calls | ~30 min |

Each target renders `kernel-metadata.json.tmpl` with your username (from `~/.kaggle/kaggle.json`,
or `KAGGLE_USER`), pushes a private kernel, polls every 30 s and fetches the output into
`kaggle/out/<slug>/` (gitignored). Copy what you keep into `benchmarks/`. A kernel is one file, so
a repo file it needs, like `benchmarks/quality/prompts.jsonl`, is inlined at push time through an
`__EMBED_B64:<path>__` token.

Setup is the same as `gpu-sre-toolkit/kaggle`: an API token at kaggle.com/settings, `chmod 600`,
and a phone-verified account for GPU quota.

## Getting a T4

A kernel pushed with only `enable_gpu` was assigned a **P100** both times in the toolkit repo,
and vLLM 0.35.0 refuses compute capability 6.0. `scripts/kaggle-run.sh` passes
`--accelerator NvidiaTeslaT4` (override with `KAGGLE_ACCELERATOR`). Each kernel still checks
`nvidia-smi` first and exits with `need a T4, got ...` before installing anything, so a wrong
card costs about a minute of quota. If that happens, paste the kernel into a notebook with
"GPU T4 x2" selected instead.

## Output

- `*-runs.csv`: one row per run, memory and kernel from the vLLM log, latency from the bench.
- `<run>.log`, `<run>*.json`: the raw vLLM log and bench results. Numbers in docs come from these.
- `quality-<variant>.jsonl` (quant only): the 30 answers, one at a time at temperature 0.
- `calls-<arm>.jsonl` (routing only): one line per call, with its start and end times and the GPU that answered.
- `counters-<arm>.json` (routing only): the arm's start, end and each engine's cache counters before and after.
  `cached_pct` comes from these. It is blank when there is no number, and the `cache` column says why: `off`,
  `missing`, `invalid` (negative, not a number, or more hits than lookups), `reset` or `nothing looked up`.
  A counter that isn't a number is saved as text, like `"nan"`, so the file stays valid JSON.
- `provenance.txt`: card, driver, vLLM and torch versions.
- `<slug>.txt`: the kernel's own console log.

A run that fails is kept as a `failed` row with its log. That is a result too. The
`Error in sitecustomize ... wrapt` lines at the top of every vLLM log are Kaggle's image failing
inside the venv, and harmless.

## Rehearse first

A kernel's functions run on the laptop too: import it, point `VENV` at a local vLLM install,
swap in the MX450 flags and Qwen2.5-0.5B, and call one run. `quant.py` was checked that way
before its first push. `week9.py` was checked with `llm-d-inference-sim` in place of vLLM, and once
against real vLLM on the CPU.
