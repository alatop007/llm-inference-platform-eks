# Deleting the pod that is writing the answer

Measured 2026-12-27: Qwen2.5-0.5B-Instruct, vLLM 0.35.0 on CPU, one replica behind the gateway,
single-node kind on a laptop. A client streams a long answer and `kubectl delete pod` hits the
serving pod about a second after the first token. Raw data: [wk7-drain.csv](wk7-drain.csv).

**3 of 3 answers finished.** Times are UTC.

| Attempt | First token | Delete sent | Shutdown began | Last token | Streamed after the delete | New pod Ready after |
|---|---|---|---|---|---:|---:|
| 1 | 15:11:30 | 15:11:32 | 15:11:42 | 15:12:15 | 43.1 s | 280 s |
| 2 | 15:17:00 | 15:17:01 | 15:17:12 | 15:17:41 | 39.9 s | 275 s |
| 3 | 15:22:25 | 15:22:27 | 15:22:37 | 15:23:07 | 39.9 s | 275 s |

Three settings in `charts/vllm` do the work:

- `preStop` sleeps 10 s, so the Service stops routing to the pod before vLLM is told to stop.
- `--shutdown-timeout 90` makes vLLM finish what it is writing. The default is 0. The log says
  `draining in-flight requests count=1 timeout=90s`.
- `terminationGracePeriodSeconds: 120` covers both.

**New calls are not protected.** With one replica nothing is Ready for about 4.6 minutes, and the one
call that arrived in that window failed. That takes a second replica, not a longer drain.

Read with care:

- Three attempts show no loss in this sample. They are not an availability figure.
- The answer length was forced (`ignore_eos`, 1,000 tokens), because this model stops after 1.3 s.
- The node has no CPU for two pods, so the new one waited 45 to 50 s for the old one to go.
- Prometheus drops a pod as soon as it starts terminating. During the drain only the gateway's
  `week7_inflight_requests` shows the answer still running.
