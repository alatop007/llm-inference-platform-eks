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
NodePool limit. For two `g5.xlarge` that means 12 Spot vCPUs, not 8.

**The replacement comes from the other zone.** Karpenter 1.9.5 avoids the interrupted type and zone for
3 minutes. That is from its source, not a test.

With one replica there is nothing to take over: calls fail until the new pod has loaded the model.

## The drill

[spot-drill.tf](../terraform/spot-drill.tf) uses AWS Fault Injection Service to interrupt one GPU node.
Creating it interrupts nothing. Both the experiment and its role are limited to instances tagged
`SpotDrill`, a tag only the [GPU node class](../lab/eks/ec2nodeclass.yaml) sets.

Have two replicas serving, on two nodes. The first command only picks a target, so check it is the
right instance before running the second:

```bash
id=TEMPLATE_ID   # terraform output spot_drill_template_id
aws fis start-experiment --experiment-template-id $id --experiment-options actionsMode=skip-all
aws fis list-experiment-resolved-targets --experiment-id EXPERIMENT_ID
aws fis start-experiment --experiment-template-id $id
```

The last one costs money and can't be undone once sent.
