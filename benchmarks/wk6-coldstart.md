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

## Reproduce

Needs Docker, kind, kubectl, the AWS CLI, the `hf` CLI and a private Cloudflare R2 bucket called `models`. Put a read
and write token in `.r2-upload.env` and a read-only one in `.r2.env`. Both are gitignored. Mode 600, four lines each:

```text
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
AWS_ENDPOINT_URL_S3=https://<account-id>.r2.cloudflarestorage.com
AWS_DEFAULT_REGION=auto
```

```bash
make models-upload   # copy the pinned model to R2 and check names and sizes
make cold-start      # six pod starts on a throwaway kind cluster, about 25 minutes
```

The vLLM pods are limited to 8 GiB. `make cold-start` won't overwrite `wk6-coldstart.csv`, so move it aside first.
