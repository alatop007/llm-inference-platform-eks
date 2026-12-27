# Deleting the pod that is writing the answer

Measured 2026-12-27: Qwen2.5-0.5B-Instruct, vLLM 0.35.0 on CPU, one replica behind the gateway,
single-node kind on a laptop. A client streams a long answer and `kubectl delete pod` hits the
serving pod one to two seconds after the first token.

**The running answer survives: 5 of 5 finished. New calls do not: 27 of 31 failed.**

## The running answer

| Attempt | Streamed after the delete | New pod Ready after |
|---|---:|---:|
| 1 | 43.1 s | 280 s |
| 2 | 39.9 s | 275 s |
| 3 | 39.9 s | 275 s |
| 4 | 41.6 s | 296 s |
| 5 | 41.6 s | 277 s |

`--shutdown-timeout 90` makes vLLM finish what it is writing; the default is 0. Its log says
`draining in-flight requests count=1 timeout=90s`. `terminationGracePeriodSeconds: 120` leaves room
for that plus the 10 s `preStop` sleep. Timestamps: [wk7-drain.csv](wk7-drain.csv).

![Grafana, 15:10 to 15:44 UTC. Left: each vllm-small pod in turn, red while loading, green when Ready. Right: one request in flight during each deletion.](wk7-drain-dashboard.png)

The small spike at 15:28 is a test of the call script, not a deletion.

## New calls

One short call every 10 s during attempt 5, no retries ([wk7-newcalls.csv](wk7-newcalls.csv)):

| After the delete | Result | Why |
|---|---|---|
| 0 to 10 s | 1 of 1 worked | `preStop` sleep, the old pod still serves |
| 10 to 50 s | 4 of 4 got 500 | vLLM is draining and refuses new work |
| 50 to 280 s | 23 of 23 got 502 | no pod to reach until the new one is Ready |
| after 280 s | 3 of 3 worked | |

The 500s come from the old pod. When every endpoint of a Service is terminating, Kubernetes may still
route to one that passes its readiness check. So `preStop` only moves new traffic away if another
replica is Ready. The fix is a second replica, not a longer drain. That is not tested here.

![Outcomes per 5 minutes: failed small requests in red climb from 15:33, during attempts 4 and 5.](wk7-drain-outcomes.png)

## Read with care

- Five attempts show no lost answer in this sample. They are not an availability figure.
- The answer length was forced (`ignore_eos`, 1,000 tokens), because this model stops after 1.3 s.
- The node has no CPU for two pods, so each new one first waited about 45 to 50 s for the old one to go.
- Attempt 4 has the same pattern, with a 43 s hole where the test script was interrupted.
- Prometheus drops a pod as soon as it starts terminating. During the drain only the gateway's
  `week7_inflight_requests` shows the answer still running.
