import csv
import matplotlib.pyplot as plt

with open("benchmarks/wk5-batching.csv", newline="") as f:
    rows = list(csv.DictReader(f))

x = range(len(rows))
labels = [r["max_num_seqs"] for r in rows]
col = lambda k: [float(r[k]) for r in rows]

fig, ax1 = plt.subplots(figsize=(7.5, 4.2))
ax1.set_xlabel("--max-num-seqs (128 requests at once, 256 in / 128 out, T4, Llama-3.1-8B AWQ)")
ax1.set_ylabel("Output throughput (tok/s)", color="tab:blue")
ax1.plot(x, col("output_tok_s"), marker="o", color="tab:blue", label="Output tok/s")
ax1.tick_params(axis="y", labelcolor="tab:blue")
ax1.set_xticks(list(x), labels)
ax1.set_ylim(0, 300)

ax2 = ax1.twinx()
ax2.set_yscale("log")
ax2.set_ylabel("Latency (ms, log)", color="tab:red")
ax2.plot(x, col("itl_p95_ms"), marker="s", color="tab:red", label="ITL p95")
ax2.plot(x, col("tpot_p95_ms"), marker="^", linestyle="--", color="tab:orange", label="TPOT p95")
ax2.axhline(60, color="gray", linestyle=":", label="60 ms")
ax2.tick_params(axis="y", labelcolor="tab:red")

l1, n1 = ax1.get_legend_handles_labels()
l2, n2 = ax2.get_legend_handles_labels()
ax1.legend(l1 + l2, n1 + n2, loc="upper left", fontsize=8)
plt.title("vLLM 0.35.0 on Kaggle T4: throughput vs decode latency")
plt.tight_layout()
plt.savefig("benchmarks/wk5-batching.png", dpi=150)
