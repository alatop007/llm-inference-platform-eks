# A real Spot interruption for one GPU node. Creating this interrupts nothing.
# The tag comes from lab/eks/ec2nodeclass.yaml, so only this lab's GPU nodes can be hit.
locals {
  spot_drill_tag = { key = "SpotDrill", value = var.name }
}

resource "aws_iam_role" "spot_drill" {
  name = "${var.name}-spot-drill"
  tags = local.tags
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "fis.amazonaws.com" }
      Condition = { StringEquals = { "aws:SourceAccount" = var.approved_account_id } }
    }]
  })
}

resource "aws_iam_role_policy" "spot_drill" {
  name = "interrupt-one-gpu-node"
  role = aws_iam_role.spot_drill.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "ec2:SendSpotInstanceInterruptions"
        Resource  = "arn:aws:ec2:${var.region}:${var.approved_account_id}:instance/*"
        Condition = { StringEquals = { "aws:ResourceTag/${local.spot_drill_tag.key}" = local.spot_drill_tag.value } }
      },
      { Effect = "Allow", Action = "ec2:DescribeInstances", Resource = "*" }
    ]
  })
}

resource "aws_fis_experiment_template" "spot_drill" {
  description = "Interrupt one GPU Spot node"
  role_arn    = aws_iam_role.spot_drill.arn
  tags        = merge(local.tags, { Name = "${var.name}-spot-drill" })

  # Once sent, a notice cannot be taken back, so there is nothing for an alarm to stop.
  stop_condition { source = "none" }
  experiment_options {
    account_targeting            = "single-account"
    empty_target_resolution_mode = "fail"
  }

  action {
    name      = "interrupt"
    action_id = "aws:ec2:send-spot-instance-interruptions"
    parameter {
      key   = "durationBeforeInterruption"
      value = "PT2M"
    }
    target {
      key   = "SpotInstances"
      value = "one-gpu-node"
    }
  }

  target {
    name           = "one-gpu-node"
    resource_type  = "aws:ec2:spot-instance"
    selection_mode = "COUNT(1)"
    resource_tag {
      key   = local.spot_drill_tag.key
      value = local.spot_drill_tag.value
    }
    filter {
      path   = "State.Name"
      values = ["running"]
    }
  }
}

output "spot_drill_template_id" {
  description = "aws fis start-experiment --experiment-template-id takes this"
  value       = aws_fis_experiment_template.spot_drill.id
}
