#!/usr/bin/env bash
# Can this account run GPU Day? Read-only and free. Exits non-zero if not.
#   AWS_PROFILE=... scripts/week8-preflight.sh
set -euo pipefail
: "${AWS_PROFILE:?Use a named personal profile}"
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1 AWS_PAGER=""
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
failed=0
say() { printf '%-5s %s\n' "$1" "$2"; if [[ $1 == FAIL ]]; then failed=1; fi; }
aws sts get-caller-identity > /dev/null || { say FAIL "not signed in: run aws login"; exit 1; }

# All at once, each into its own file. A failed call leaves an empty file, which fails its check.
quota() { aws service-quotas get-service-quota --service-code ec2 --quota-code "$1" --query Quota.Value --output text; }
quota L-3819A6DF > "$tmp/gpu" &
quota L-34B43A08 > "$tmp/cpu" &
aws eks describe-cluster-versions --cluster-versions 1.35 \
  --query 'clusterVersions[0].versionStatus' --output text > "$tmp/eks" &
# Terraform takes the first two by name. AWS returns them in any order.
aws ec2 describe-availability-zones --filters Name=opt-in-status,Values=opt-in-not-required \
  --query 'AvailabilityZones[].[ZoneName]' --output text | sort | head -2 > "$tmp/zones" &
aws ec2 describe-instance-type-offerings --location-type availability-zone \
  --filters Name=instance-type,Values=g5.xlarge --query 'InstanceTypeOfferings[].[Location]' --output text > "$tmp/sold" &
aws ssm get-parameter --query Parameter.Value --output text \
  --name /aws/service/eks/optimized-ami/1.35/amazon-linux-2023/x86_64/nvidia/recommended/image_id > "$tmp/ami" &
aws ec2 describe-spot-price-history --instance-types g5.xlarge t3.large --product-descriptions Linux/UNIX \
  --start-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --query 'SpotPriceHistory[].[InstanceType,AvailabilityZone,SpotPrice]' --output text > "$tmp/prices" &
aws ec2 get-spot-placement-scores --instance-types g5.xlarge --target-capacity 3 --region-names us-east-1 \
  --query 'SpotPlacementScores[0].Score' --output text > "$tmp/score" 2> /dev/null &
wait

enough() { [[ $1 =~ ^[0-9.]+$ ]] && awk -v a="$1" -v b="$2" 'BEGIN { exit !(a >= b) }'; }
gpu=$(< "$tmp/gpu") cpu=$(< "$tmp/cpu") eks=$(< "$tmp/eks") ami=$(< "$tmp/ami") score=$(< "$tmp/score")
if enough "$gpu" 12; then say ok "GPU Spot quota $gpu vCPUs: room for a third g5.xlarge, if AWS has one to sell"
elif enough "$gpu" 8; then say WARN "GPU Spot quota $gpu vCPUs: skip the Spot drill, no room for the replacement"
else say FAIL "GPU Spot quota is '$gpu' vCPUs. Two g5.xlarge need 8, the drill 12"; fi
if enough "$cpu" 4; then say ok "standard Spot quota $cpu vCPUs"; else say FAIL "standard Spot quota is '$cpu' vCPUs, need 4"; fi
if [[ $eks == STANDARD_SUPPORT ]]; then say ok "EKS 1.35 is in standard support"; else say FAIL "EKS 1.35 is '$eks'"; fi
if [[ $ami =~ ^ami-[0-9a-f]+$ ]]; then say ok "NVIDIA node image $ami"; else say FAIL "no NVIDIA node image for EKS 1.35"; fi
[[ -s $tmp/zones ]] || say FAIL "could not list zones"
while read -r zone; do
  if grep -qx "$zone" "$tmp/sold"; then say ok "g5.xlarge is sold in $zone"; else say FAIL "g5.xlarge is not sold in $zone"; fi
  awk -v z="$zone" '$2 == z { printf "      %s Spot in %s: $%.3f/hr\n", $1, z, $3 }' "$tmp/prices"
  price=$(awk -v z="$zone" '$1 == "g5.xlarge" && $2 == z { print $3; exit }' "$tmp/prices")
  if ! enough "$price" 0; then say FAIL "no g5.xlarge Spot price in $zone"
  elif enough "$price" 0.80; then say FAIL "g5.xlarge Spot in $zone is over the \$0.80 limit"; fi
done < "$tmp/zones"
[[ $score =~ ^[0-9]+$ ]] && printf '      Spot placement score for three g5.xlarge: %s of 10\n' "$score"
if (( failed )); then echo "Not ready"; exit 1; fi
echo "Ready. Also run: make destroy-check"
