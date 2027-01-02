# Week 7: the EKS setup

Decided 2026-12-27. Written and tested against a mock AWS provider, not applied yet.

| Choice | Why |
|---|---|
| Terraform copied from `gpu-sre-toolkit` at `4cc5271` | It has already built a working cluster. Copied file by file, never state or `.env` |
| Its own state in `~/.local/state/llm-w7/` | Destroying this lab can't touch the toolkit's, and no state lands in a public repo |
| EKS 1.35 with Karpenter 1.9.5 | 1.34 left standard support on 2 December 2026, and extended support costs six times as much per hour. Recheck the pair on the day |
| Private nodes behind one NAT gateway | Nodes get no public address. One NAT is enough for a lab, and it bills by the hour even when idle |
| Public API open to one `/32` only | Only my own address can reach it. Nodes use the private endpoint |
| Two `t3.large` Spot nodes for controllers and Grafana | The full stack did not fit on one in the toolkit |
| One `g5.xlarge` Spot GPU per pod, two at most | Enough for two models, or one model with a second replica, not both. No on-demand fallback, so no surprise price: [decision 003](003-gpu-capacity.md) |
| GPU disks at 400 MB/s | The vLLM image is 10 GB, and the default disk writes 125 MB/s. A few cents a day. The gain isn't measured yet |

## What could go wrong

- **Spot can take a GPU back mid-run.** Then the run is void, not slow. Repeat it.
- **The limits are not a spending cap.** During a Spot interruption three GPUs run for a few minutes,
  which needs a quota of 12 Spot vCPUs. Only teardown stops the bill.
- **Data can cost more than the GPUs.** Every new GPU node pulls the 10 GB image through the NAT gateway
  at $0.045 per GB. Public subnets would avoid it. For one short session the private nodes stay.

## Teardown order

1. Workloads and Helm releases.
2. The NodePool, then wait until no GPU instance is left. Karpenter must still be running to remove them.
3. The node class, which also removes the instance profile Karpenter made.
4. Images in the registry, because Terraform won't delete a registry that still holds some.
5. `make down`, then `make destroy-check`.

Prometheus, KEDA and the GPU Operator own nothing in AWS, so they go with the cluster.
