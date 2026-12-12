import csv
import matplotlib.pyplot as plt

with open("benchmarks/wk6-quant.csv", newline="") as f:
    rows = list(csv.DictReader(f))

# 320 GB/s divided by the bytes read per token (the safetensors size, minus AWQ's unused copy)
ceiling = {"fp16": 320 / 6.17, "awq": 320 / 2.07, "gptq": 320 / 2.07, "fp8": 320 / 4.02}
labels = ["fp8 (output broken)" if r["variant"] == "fp8" else r["variant"] for r in rows]

fig, ax = plt.subplots(figsize=(7.5, 4.2))
for off, col, name, color in [(-0.2, "c1_tok_s", "concurrency 1", "tab:blue"),
                              (0.2, "c16_tok_s", "concurrency 16", "tab:orange")]:
    bars = ax.bar([i + off for i in range(len(rows))], [float(r[col]) for r in rows],
                  0.4, label=name, color=color)
    ax.bar_label(bars, fmt="%.0f", fontsize=8)
    if rows[-1]["variant"] == "fp8":
        bars[-1].set_alpha(0.35)
for i, r in enumerate(rows):
    y = ceiling[r["variant"]]
    ax.hlines(y, i - 0.4, i, colors="black", linestyles="--", label="P3 ceiling, one sequence" if i == 0 else None)
ax.set_xticks(range(len(rows)), labels)
ax.set_ylabel("output tok/s")
ax.set_title("Qwen2.5-3B on a T4, vLLM 0.35.0")
ax.legend(fontsize=8)
plt.tight_layout()
plt.savefig("benchmarks/wk6-quant.png", dpi=150)
