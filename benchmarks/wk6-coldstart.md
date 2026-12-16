# Cold start: R2 pull vs Hugging Face download

Measured 2026-12-16 with `make cold-start`: Qwen2.5-0.5B-Instruct (1.0 GB, revision `7ae5576`),
vLLM 0.35.0 on CPU, bfloat16, single-node kind on a laptop (i7-1165G7, 15 GB). Images were
already on the node. Raw data: [wk6-coldstart.csv](wk6-coldstart.csv).

Seconds from `kubectl create` to Ready:

| Round | R2 | of which R2 fetch | Hugging Face |
|---|---:|---:|---:|
| 1 | 324 | 50 | 220 |
| 2 | 170 | 19 | 194 |
| 3 | 204 | 28 | 217 |
| Median | 204 | 28 | 217 |

**No winner at this size.** The 13 s gap between medians is smaller than the spread between rounds
of one source. Most of each start is vLLM coming up on CPU, not the fetch, so that is the part
to shorten.

Read with care:

- R2 round 1 was the first pod on a fresh node and is the outlier.
- R2 always ran first within a round.
- The laptop was busy with other containers and its swap was full.
- One home connection. A cloud node sees different bandwidth to both.
