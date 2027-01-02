# When a Spot node goes away

AWS gives two minutes' notice. Rehearsed on 2026-12-27 with fake engines and simulated nodes. A real
interruption hasn't been run yet.

## What should happen

1. The notice goes through EventBridge and a queue to Karpenter, which drains the node.
2. The pod leaves the Service and waits 10 s, so new calls go elsewhere.
3. vLLM gets up to 90 s to finish the answers it has started. Longer ones are cut off.
4. Karpenter orders a replacement while the old node is still draining.

## What the rehearsal found

**The gateway kept calling the leaving pod.** It reused open connections, so the pod went on getting
new calls for 10.5 to 10.9 s, until it shut down. One call in two runs failed with a 502. With a new
connection per call they stop within 0.6 s, and no call failed in two runs.

**You need quota for one more GPU than the limit.** With both GPUs in use, Karpenter ordered the
replacement within 3 s, so three nodes ran at once. Nodes that are leaving don't count towards the
NodePool limit. For two `g5.xlarge` that means 12 Spot vCPUs, not 8. Quota only allows the third node. AWS
still has to have one.

**The replacement comes from the other zone.** Karpenter 1.9.5 avoids the interrupted type and zone for
3 minutes. That is from its source, not a test.

**Deleting one of two busy pods lost nothing.** Run on 2027-01-01 with fake engines, the real chart and
24 calls at once: 3 calls were still open when the pod began to shut down, and all of them finished.

**Right after a scale-out it is close.** The old pod still holds most of the queue. Deleted straight away on
2027-01-02, it had 19 calls left and needed 62 of its 90 s, at a guessed 12 ms per token. None of the 87 calls
was lost, but slower tokens or longer answers would have been cut off.

With one replica there is nothing to take over: calls fail until the new pod has loaded the model.

## The drill

[spot-drill.tf](../terraform/spot-drill.tf) uses AWS Fault Injection Service to interrupt one GPU node.
Creating it interrupts nothing. Both the experiment and its role are limited to instances tagged
`SpotDrill`, a tag only the [GPU node class](../lab/eks/ec2nodeclass.yaml) sets.

Have two replicas serving, on two nodes, with calls running so there is something to lose:

```bash
python scripts/week8_load.py load.jsonl --at-once 24 --tokens 2000   # needs httpx
```

Then, with `scripts/week8-env.sh` sourced:

```bash
python3 scripts/week8_drill.py preview   # AWS picks a target and does nothing to it
python3 scripts/week8_drill.py live      # asks first. Costs money, can't be undone
python3 scripts/week8_drill.py follow    # only if live was cut short. Submits nothing
```

AWS picks one tagged instance at random, and picks again on every run. So `live` refuses unless the tagged
instances are exactly the two nodes serving `chat`, and the dry run passed for those two and this template. After
you confirm, it checks all of that again, then the account, the quota (12) and the time (20 minutes before
teardown). A dry run doesn't test the role's permissions.

`live` then watches until AWS says the interruption **and** the experiment completed, two pods are Ready again, and the
replacement has written a whole answer to a real call. Ready only means `/health` answers. Both pods must still be
Ready at the end: a short recovery is a time, not a result. It writes the times to `spot.env`.

The proof comes from `$DAY/load.jsonl`, so `live` refuses to start unless `week8_load.py` is writing it.

Submitting the experiment is not the notice. AWS can refuse, or take a while. The notice counts as seen when
Karpenter records `SpotInterrupted` for the node, and only then is there a time from notice to recovery. That event has
Karpenter's clock on it: if it lands after the drain it caused, the clocks disagree and that time isn't given either.

| Exit | Meaning |
|---|---|
| 0 | it worked. Now check for losses |
| 1 | it failed, or was never submitted |
| 2 | unclear. The experiment ID is saved: investigate, or run `follow` |

It never submits a second experiment, even if AWS didn't answer the first time.

## Was anything lost?

Counting lines that aren't `ok` is not enough: an empty log counts as zero too, and so does one that never
recorded the calls still open. So the load generator logs each call before sending it and again when it ends,
and every answer names the pod that wrote it. The chart sets vLLM's `system_fingerprint` to the pod name.

```bash
. "$DAY/spot.env"
python3 scripts/week8_check.py loss load.jsonl --began "$SPOT_SUBMITTED" --draining "$DRAINING" --drained "$DRAINED" \
  --recovered "$ANSWERED" --leaving "$LEAVING" --staying "$STAYING" --save verdict.txt
```

Losses count from the submission until the replacement's first whole answer. It says `PASS` only if every call in that window
finished, at least one was open on the pod when it began to leave, and the other pod answered one sent during the
drain. Missing evidence is `INCONCLUSIVE`, exit code 2. So is a log with a garbled line, an impossible time or a
call that ended twice, unless a loss is already known.

Every verdict counts the calls that completed, were lost, were cancelled or are unresolved. `--wait` keeps looking
while calls are open, even after the first loss. Times need milliseconds (`date +%s.%3N`): whole seconds hide a
failure in the last one.
