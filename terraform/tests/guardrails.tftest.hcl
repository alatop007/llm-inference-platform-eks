# $0 tests. mock_provider means no AWS credentials and no API calls; command =
# plan means nothing is ever created. Run them as often as you like:
#
#   make tf-test
#
# These assert the cost posture, not that AWS works. Every one encodes a mistake
# that would show up on a bill rather than as an error.

mock_provider "aws" {
  # the module tree reads these at plan time. left to the generator they come
  # back as random strings, and the AWS provider rejects them as malformed ARNs
  # and non-JSON policies before any assertion gets a chance to run.
  mock_data "aws_availability_zones" {
    defaults = {
      names = ["us-east-1a", "us-east-1b", "us-east-1c", "us-east-1d"]
    }
  }

  mock_data "aws_caller_identity" {
    defaults = {
      account_id = "123456789012"
      arn        = "arn:aws:iam::123456789012:user/test"
      id         = "123456789012"
    }
  }

  mock_data "aws_iam_session_context" {
    defaults = {
      issuer_arn = "arn:aws:iam::123456789012:role/test"
    }
  }

  mock_data "aws_iam_policy_document" {
    defaults = {
      json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}"
    }
  }

  mock_data "aws_partition" {
    defaults = {
      partition   = "aws"
      dns_suffix  = "amazonaws.com"
      id          = "aws"
      credentials = "aws"
    }
  }
}

# k8s_version and karpenter_version are deliberately NOT set here. A value set in
# this block overrides the default in variables.tf, so the assertion below would
# be checking this file against itself: until 2026-11 it did, and changing the
# real default to 1.33 passed the whole suite. The guardrail has to read the
# value that actually deploys.
variables {
  approved_account_id = "123456789012"
  operator_cidr       = "192.0.2.1/32"
  region              = "us-east-1"
}

run "control_plane_is_on_standard_support" {
  command = plan

  # extended support bills $0.60/hr against $0.10/hr for an identical cluster.
  # extend this list only after checking: aws eks describe-cluster-versions
  assert {
    condition     = var.k8s_version == "1.35" && var.name == "llm-w7"
    error_message = "k8s_version ${var.k8s_version} is not on the known standard-support list. Check 'aws eks describe-cluster-versions' before pinning: extended support is 6x the control plane cost"
  }
}

run "one_nat_gateway_not_one_per_az" {
  command = plan

  # $0.045/hr each, billed whether or not a pod exists. one per AZ doubles the
  # standing cost of a lab that never needs the availability.
  assert {
    condition     = length(module.vpc.natgw_ids) == 1
    error_message = "expected exactly 1 NAT gateway, got ${length(module.vpc.natgw_ids)}; check single_nat_gateway"
  }

  assert {
    condition     = length(module.vpc.private_subnets) == 2
    error_message = "expected 2 private subnets, got ${length(module.vpc.private_subnets)}"
  }
}

run "karpenter_can_discover_the_network" {
  command = plan

  # Week 2 installs Karpenter without editing this config, which only works if
  # it can find the subnets by tag. Silent failure mode: pods stay Pending.
  # lookup, not an index: with the tag deleted an index is an "Invalid index"
  # error rather than a failed assertion, which hides the message below and makes
  # terraform skip every run block after this one.
  assert {
    condition     = lookup(module.vpc.private_subnet_objects[0].tags, "karpenter.sh/discovery", "") == var.name
    error_message = "private subnets are missing karpenter.sh/discovery=${var.name}; Week 2's NodePool will not find them"
  }
}

run "karpenter_matches_the_manifests_and_the_helm_install" {
  command = plan

  # Two couplings that break silently and are both knowable without applying.
  #
  # v21 switched Karpenter from IRSA to EKS Pod Identity, and the association
  # targets a namespace. If this drifts from where helm installs the controller,
  # the controller runs with no permissions and every NodeClaim fails to launch
  # with an IAM error, on the meter, an hour into the session.
  assert {
    condition     = module.karpenter.namespace == "kube-system"
    error_message = "Karpenter pod identity namespace is '${module.karpenter.namespace}', but the helm install and outputs.tf both target kube-system"
  }

  # lab/eks/*.yaml use karpenter.sh/v1 and karpenter.k8s.aws/v1. Those APIs did
  # not exist before chart v1, so pinning the chart below v1 makes every manifest
  # in that directory unappliable.
  assert {
    condition     = var.karpenter_version == "1.9.5"
    error_message = "karpenter_version is '${var.karpenter_version}'; lab/eks manifests use the v1 APIs and need a 1.x chart"
  }
}

run "dedicated_non_disposable_registry" {
  command = plan
  assert {
    condition     = aws_ecr_repository.gateway.name == "llm-w7-gateway" && !aws_ecr_repository.gateway.force_delete
    error_message = "Check the gateway repository name and empty-before-destroy rule."
  }
}

run "spot_drill_hits_one_tagged_gpu_node" {
  command = plan
  assert {
    condition = (
      one(aws_fis_experiment_template.spot_drill.target).selection_mode == "COUNT(1)" &&
      one(aws_fis_experiment_template.spot_drill.target).resource_type == "aws:ec2:spot-instance"
    )
    error_message = "The drill must pick exactly one Spot instance."
  }
  assert {
    condition = alltrue([for t in one(aws_fis_experiment_template.spot_drill.target).resource_tag :
    lookup(yamldecode(file("../lab/eks/ec2nodeclass.yaml")).spec.tags, t.key, "") == t.value])
    error_message = "The drill looks for a tag that lab/eks/ec2nodeclass.yaml does not put on GPU nodes."
  }
  assert {
    condition = (
      jsondecode(aws_iam_role_policy.spot_drill.policy).Statement[0].Condition.StringEquals ==
      { "aws:ResourceTag/SpotDrill" = "llm-w7" }
    )
    error_message = "The drill's role may only interrupt instances tagged SpotDrill."
  }
}

run "karpenter_hears_spot_notices" {
  command = plan
  assert {
    condition     = contains(keys(module.karpenter.event_rules), "spot_interrupt")
    error_message = "No EventBridge rule sends Spot interruption notices to Karpenter's queue."
  }
}
