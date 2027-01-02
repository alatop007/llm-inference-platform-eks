# 003: Spot GPUs only, no on-demand fallback

**Accepted for the lab.** Written 2027-01-02, not run on AWS yet. The
[GPU NodePool](../../lab/eks/nodepool-gpu-spot.yaml) allows Spot and nothing else. If AWS has no Spot GPU, the pod stays
Pending.

## Why

This is a session of a few hours with a fixed budget. Waiting costs me time. A silent switch to on-demand costs money I
didn't agree to.

## Options

| | Protects | Price |
|---|---|---|
| **Spot only** | the budget | a pod can wait for ever |
| Spot, then on-demand | the service, when Spot runs out | one more value in the NodePool, a second quota, a bill that can jump |
| On-demand for normal load, Spot for peaks | a minimum that Spot can't take away | those GPUs, all day |

For a product I would take the third, with at least two replicas and one of them on-demand:

- **A replacement probably misses Spot's two-minute notice.** In an earlier lab a GPU node took
  [91 s](https://github.com/alatop007/gpu-sre-toolkit/blob/main/docs/karpenter-kwok.md) to be Ready on EKS, and here a
  10 GB image and the model come after that. Falling back to on-demand isn't any faster.
- **One replica is not a minimum.** When I deleted the only one, [27 of 31 new calls](../../benchmarks/wk7-drain.md) failed.

I have tested neither option.

## What to know before relying on Spot

- **An interruption needs quota for one GPU more than the limit.** The replacement is ordered while the old node is
  still draining. For two `g5.xlarge` that is 12 Spot vCPUs, not 8. [Rehearsed](../spot.md) with simulated nodes.
- Quota is permission, not stock. AWS may still have nothing to sell.
- The NodePool limit of two GPUs is not a spending limit.
- Two models use both GPUs, so then neither can scale out.

**Look again when** a missed request costs more than an on-demand GPU. Decide the smallest number of healthy replicas and
the most it may cost, then test the switch in both directions. The rest of the setup is in
[week7-eks.md](week7-eks.md).
