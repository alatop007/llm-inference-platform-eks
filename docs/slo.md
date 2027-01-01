# SLOs

Proposed 2026-12-27 for `chat` (Qwen2.5-1.5B-Instruct, fp16) on one T4. To be checked again on EKS.

| SLO | Target | Where it stands |
|---|---|---|
| p95 time to first token (TTFT) | under 1,500 ms | met at 8 at once: 854 and 837 ms |
| p95 gap between tokens (ITL) | under 60 ms | met at 8 at once: 21 ms in both runs |
| Availability over 30 days | at least 99.5% | not measured |

**The latency targets hold for up to 8 requests at once per T4.** 16 missed TTFT in 2 of 3 runs, and
9 to 15 are untested. Those were 512-token prompts. With 2,000 tokens that are not in the cache, 8 at
once takes [about 3.8 s](deep-dives/routing-tier.md). With [autoscaling](autoscaling.md) on, vLLM runs 8 and
the rest wait. Without it, nothing enforces the limit.

## How each one is measured

- **TTFT:** from sending the request to the first streamed event, p95 over every request in the run.
  Exactly 1,500 ms is a miss. Failed requests are reported next to it, never dropped.
- **ITL:** the time between streamed events, p95 over all gaps. In these runs one event was one token.
- **Availability:** finished requests out of all valid ones, counted at the gateway per model:

  ```promql
  sum by (model) (increase(week7_requests_total{namespace="week7",outcome="complete"}[30d]))
    / sum by (model) (increase(week7_requests_total{namespace="week7"}[30d]))
  ```

  Errors, cut streams and cancelled calls all count as failures. The gateway can't tell a user who
  left from a dropped connection. Requests the gateway rejects with a 400 don't count.
- **Goodput:** requests per second that finish with TTFT under 1,500 ms and their own p95 gap under
  60 ms. Measured: 1.3 per second at 8, and 1.7 to 2.0 at 16. 16 gets more done, but its slowest
  requests miss the target, so the limit stays at 8.

## What the dashboard can't tell you yet

- **Whether p95 is just under or just over target.** vLLM's TTFT buckets jump from 1.0 to 2.5 s, and
  ITL from 50 to 75 ms. Below 1.0 s and 50 ms is a pass. In between, rerun `kaggle/week7.py`.
- **30 days of availability.** Prometheus keeps 10 days in the lab.
- **An outage of the gateway itself.** It can't count calls that never reach it. That needs a probe
  from outside.
- **Whose fault an error is.** A bad request that vLLM refuses, such as a prompt that is too long, counts
  as an error.

## Error budget

0.5% of valid requests over 30 days. With 20,000 requests, 100 may fail. No traffic means no data, not
100%.

| Budget used | What to do |
|---|---|
| 50% | Look into the biggest cause of failures |
| 80% | Hold risky changes |
| 100% | Ship reliability fixes only, roll back the cause and write down what happened. Resume after a budget review |

Look into latency misses even with budget left. Unusable output is a failure whatever the numbers say:
the FP8 build in [wk6-quant](../benchmarks/wk6-quant.md) was fast and wrong on all 30 prompts.

**With one replica, replacing a pod is expensive.** On kind it failed new calls for about 4.5 minutes.
At steady traffic that is 2% of the monthly budget each time.

## Evidence

| | |
|---|---|
| Setup | Kaggle T4, vLLM 0.35.0, revision `989aa798`, client on the same machine, no gateway |
| Traffic | 512 random tokens in, 256 out, 100 requests per run after 3 warm-ups, no cached prompts |
| Runs | 2026-12-27, 17:53 to 17:55, 20:23 to 20:30 and 20:40 to 20:53 UTC: [wk7-serving](../benchmarks/wk7-serving.md) |
| Pod deletion | 5 of 5 running answers finished, 27 of 31 new calls failed, `small` on kind: [wk7-drain](../benchmarks/wk7-drain.md) |
| Not measured | availability, real chat traffic, latency through the gateway, `small` on a GPU, anything on EKS |
| Decision | Go to EKS with 8 as the limit. Test it direct and through the gateway, and keep those rows apart |
