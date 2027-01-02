# How the numbers were taken

These are separate experiments, not a leaderboard. A T4 with its client on the same machine, a CPU on a laptop and a
fake engine that sleeps answer different questions. Don't compare across rows.

| Question | How | Result | Evidence |
|---|---|---|---|
| How far does batching go? | Llama-3.1-8B AWQ, one T4, 128 requests, different `--max-num-seqs` in two sessions | 159 tok/s at 8, 273 at the default | [CSV](wk5-batching.csv), [plot](wk5-batching.png), [why](../docs/deep-dives/kv-cache-math.md) |
| fp16, int4 or FP8? | Qwen2.5-3B, one T4, 512 tokens in, 256 out. 20 requests at 1, 200 at 16. 30 prompts graded by hand | int4 1.5x at 16, 6 of 30 answers worse | [CSV](wk6-quant.csv), [report](wk6-quant.md) |
| R2 or Hugging Face for a cold start? | Qwen2.5-0.5B, CPU, kind, three starts each, images already there | no winner: median 204 s and 217 s | [CSV](wk6-coldstart.csv), [report](wk6-coldstart.md) |
| How many requests at once? | Qwen2.5-1.5B fp16, one T4, 100 requests per run after 3 warm-ups, 512 in, 256 out | 8 | [CSV](wk7-serving.csv), [raw](wk7/), [report](wk7-serving.md) |
| What does deleting a pod break? | 0.5B on CPU, one replica, five streams, and one new call every 10 s | 5 of 5 streams finished, 27 of 31 new calls failed | [streams](wk7-drain.csv), [new calls](wk7-newcalls.csv), [report](wk7-drain.md) |
| When does scaling start? | A real queue on a CPU. Simulated nodes for the rest | 8 s to order a node, 93 s to placement | [queue](wk8-kind-spike.csv), [nodes](wk8-kwok-scaleout.csv), [report](../docs/autoscaling.md) |
| Does a new replica get calls? | Fake engines that take 2 s a call, 16 at once | 0 of 112, then 95 of 180 | [CSV](wk8-spread.csv), [report](../docs/autoscaling.md) |
| Which replica should answer? | 1.5B on two T4s behind the llm-d router, 36 arms, 5,130 calls in all | follow-ups about 4x sooner, p95 no better | [CSV](wk9-routing.csv), [run 1](wk9/), [run 2](wk9b/), [report](../docs/deep-dives/routing-tier.md) |

## What the words mean

- **At once** is a cap on open calls, not a rate per second. `--max-num-seqs` is a separate limit, inside the server.
- **TTFT** is from sending the request to the first streamed event, p95 over requests. **ITL** is the gap between
  events, p95 over all gaps. A p95 is not a maximum: the worst p95 gap was 30 ms, the longest single gap 448 ms.
- **Output tok/s** is generated tokens over wall time. Prompt tokens don't count.
- **Inside the targets** means p95 TTFT under 1,500 ms and p95 ITL under 60 ms, on unrounded values.

## Rules

- **A miss is a result.** It stays in the table. A run that didn't finish is left out, and the report says why.
- **Repeated prompts don't count.** Three serving runs reused theirs and were answered from the cache. They are marked
  `warm` and left out. Later runs use new prompts and stop if more than 5% came from the cache.
- **First turns and follow-ups are separate** in the routing tests. Mixed together they hide why p95 doesn't move.
- **A blank cache share is not 0%.** It means there was no number.
- **HTTP 200 is not a finished answer.** A stream counts when it had text, a normal finish and `[DONE]`.
- **Never average p95s.** Each run gets its own.

## For the EKS run

None of this is measured yet. It is written down first so the result can't pick the method.

- **Scale-out** runs from the first queue reading over 5 to the new pod's first whole answer. Each stage is timed on its
  own. The simulated run stops at placement, so only the stages up to there can be compared.
- **Disruption** counts every call from the delete, or from submitting the interruption, until the recovery: completed,
  lost, cancelled or unresolved. It passes only if all of them completed, one was open on the pod that left, and the
  other pod answered one sent during the drain. An empty window is inconclusive.
- **Cost per million output tokens** = GPU node price per hour x 1,000,000 / (3,600 x output tok/s), from the same run. It
  leaves out idle time, the control plane and the network. The bill for the whole session goes next to it.
