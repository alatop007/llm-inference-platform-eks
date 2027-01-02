#!/usr/bin/env bash
set -euo pipefail
umask 077
die() { printf '%s\n' "$*" >&2; exit 1; }
action=${1:?identity, destroy-check, status, plan, up or down}
case "$action" in identity|destroy-check|status|plan|up|down) ;; *) die "Unknown operation" ;; esac
: "${AWS_PROFILE:?Use a named personal profile}"
[[ ${AWS_REGION:-} == us-east-1 ]] || die "Only the reviewed us-east-1 lab is supported"
[[ ${W7_ACCOUNT:-} =~ ^[0-9]{12}$ ]] || die "Supply the approved account number privately"
export AWS_PAGER="" AWS_DEFAULT_REGION="$AWS_REGION"
cloud() { aws "$@" --profile "$AWS_PROFILE" --region "$AWS_REGION"; }
actual=$(cloud sts get-caller-identity --query Account --output text)
[[ $actual == "$W7_ACCOUNT" ]] || die "Wrong account"
printf 'Approved account matched, region %s\n' "$AWS_REGION"
if [[ $action == identity ]]; then exit 0; fi

left=0 unknown=0
# check LABEL aws-arguments. Sorts the answer into empty, left, or AWS didn't say.
check() {
  local label=$1 found count
  shift
  if ! found=$(cloud "$@" --output json) || ! count=$(python3 -c 'import json, sys
found = json.load(sys.stdin)
print(len(found) if type(found) is list else sys.exit(1))' <<<"$found" 2> /dev/null); then
    printf '%s: lookup failed\n' "$label" >&2
    unknown=1
  elif (( count )); then
    printf '%s: %s left. Look at it privately\n' "$label" "$count" >&2
    left=1
  else
    printf '%s: empty\n' "$label"
  fi
}

inventory() {
  check EKS eks list-clusters --query clusters
  check EC2 ec2 describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down \
    --query 'Reservations[].Instances[].InstanceId'
  check NAT ec2 describe-nat-gateways --filter Name=state,Values=pending,available,deleting \
    --query 'NatGateways[].NatGatewayId'
  check ELBv2 elbv2 describe-load-balancers --query 'LoadBalancers[].LoadBalancerArn'
  check ClassicELB elb describe-load-balancers --query 'LoadBalancerDescriptions[].LoadBalancerName'
  check EBS ec2 describe-volumes --query 'Volumes[].VolumeId'
  check EIP ec2 describe-addresses --query 'Addresses[].PublicIp'
  check ECR ecr describe-repositories --query 'repositories[].repositoryName'
  check LabVPC ec2 describe-vpcs --filters Name=tag:Project,Values=llm-inference-platform-eks \
    --query 'Vpcs[].VpcId'
  check LabLogs logs describe-log-groups --log-group-name-prefix /aws/eks/llm-w7/ \
    --query 'logGroups[].logGroupName'
  # The names come from the Terraform plan. Two of the roles don't mention the cluster.
  check DrillTemplate fis list-experiment-templates \
    --query "experimentTemplates[?tags.Name=='llm-w7-spot-drill'].id"
  check Roles iam list-roles --query "Roles[?contains(RoleName,'llm-w7') || starts_with(RoleName,'KarpenterController-') \
    || starts_with(RoleName,'cpu-eks-node-group-')].RoleName"
  # AWS leaves the list out when there is no queue, and [?@] turns that into an empty one.
  check Queue sqs list-queues --queue-name-prefix Karpenter-llm-w7 --query '[QueueUrls][] | [?@]'
  check EventRules events list-rules --name-prefix Karpenter --query 'Rules[].Name'
  check Key kms list-aliases --query "Aliases[?AliasName=='alias/eks/llm-w7'].AliasName"
  (( unknown == 0 )) || die "Some lookups failed; do not assume clean"
}

clean() {
  inventory
  (( left == 0 )) || die "Something is left; not clean"
  printf 'Inventory complete for the listed checks only\n'
}

if [[ $action == destroy-check ]]; then clean; exit 0; fi
[[ -f terraform/week7.tf && -f terraform/.terraform.lock.hcl ]] || die "Use the serving repo root"
[[ ${W7_STATE:-} == "$HOME/.local/state/llm-w7/$W7_ACCOUNT-$AWS_REGION" ]] || die "Wrong state path"
[[ -z ${TF_CLI_ARGS:-}${TF_CLI_ARGS_init:-}${TF_CLI_ARGS_apply:-}${TF_CLI_ARGS_destroy:-}${TF_CLI_ARGS_plan:-} ]] \
  || die "Use a fresh shell without Terraform argument overrides"
[[ ${TF_WORKSPACE:-default} == default ]] || die "Unexpected Terraform workspace"
export TF_WORKSPACE=default TF_DATA_DIR="$W7_STATE/data"
tf() { terraform -chdir=terraform "$@"; }
vars=(-var="approved_account_id=$W7_ACCOUNT" -var="operator_cidr=${W7_CIDR:?Approved IPv4 /32}"
      -var="region=$AWS_REGION" -var=name=llm-w7 -var=k8s_version=1.35 -var=karpenter_version=1.9.5)
state="$W7_STATE/terraform.tfstate"
if [[ $action == down || $action == status ]]; then
  [[ -s $state ]] || die "No dedicated state: recover it, or run destroy-check and account for everything; do not guess"
else
  clean
  support=$(cloud eks describe-cluster-versions --cluster-versions 1.35 \
    --query 'clusterVersions[0].versionStatus' --output text)
  [[ $support == STANDARD_SUPPORT ]] || die "Recheck EKS support and the version pair"
fi
mkdir -p "$W7_STATE"
tf init -reconfigure -lockfile=readonly -input=false -backend-config="path=$state"
if [[ $action == status ]]; then
  resources=$(tf state list)
  printf 'Terraform state: %s entries\n' "$(grep -c . <<<"$resources" || true)"
  in_state=0 in_aws=1
  if grep -qE '^(module\.[^.]+\.)*aws_eks_cluster\.' <<<"$resources"; then in_state=1; fi
  if ! eks=$(cloud eks describe-cluster --name llm-w7 --query cluster.status --output text 2>&1); then
    [[ $eks == *ResourceNotFoundException* ]] || die "EKS: lookup failed. Stop here and fix access first"
    in_aws=0 eks=absent
  fi
  printf 'EKS: %s\n' "$eks"
  (( in_aws == in_state )) || die "AWS and the Terraform state disagree about the cluster. Stop here and work out who made it"
  inventory
  exit 0
fi
if [[ $action == down ]]; then
  tf state list
  tf plan -destroy "${vars[@]}"
  read -r -p 'Only after workloads, NodeClaims and images are gone, type DRAINED llm-w7: ' confirm
  [[ $confirm == "DRAINED llm-w7" ]] || die "Destroy not approved"
  tf destroy "${vars[@]}"
  exit 0
fi
if [[ -s $state ]]; then
  existing=$(tf state list)
  [[ -z $existing ]] || die "Found previous state: reconcile it before a new session"
fi
if [[ $action == plan ]]; then tf plan "${vars[@]}"; exit 0; fi
[[ ${W7_MAX_USD:-} =~ ^[1-9][0-9]*$ ]] || die "Set the approved whole-dollar ceiling"
[[ ${W7_STOP_UTC:-} =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}Z$ ]] || die "Missing UTC deadline"
stop=$(date -u -d "$W7_STOP_UTC" +%s)
(( stop > $(date -u +%s) )) || die "Stop time has passed"
printf 'Manual budget USD %s; stop by %s. No automatic cut-off.\n' "$W7_MAX_USD" "$W7_STOP_UTC"
bash scripts/week8-preflight.sh || die "Preflight failed, nothing was created"
read -r -p 'After owner review, type CREATE llm-w7: ' confirm
[[ $confirm == "CREATE llm-w7" ]] || die "Apply not approved"
tf apply "${vars[@]}"
