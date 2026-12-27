terraform {
  backend "local" {}
}

variable "region" {
  type    = string
  default = "us-east-1"
}

variable "name" {
  type    = string
  default = "llm-w7"
}

variable "k8s_version" {
  type    = string
  default = "1.35"
}

variable "karpenter_version" {
  type    = string
  default = "1.9.5"
}

variable "approved_account_id" {
  type = string
}

variable "operator_cidr" {
  type = string
  validation {
    condition     = can(cidrnetmask(var.operator_cidr)) && endswith(var.operator_cidr, "/32")
    error_message = "Use only the approved operator's public IPv4 address with /32."
  }
}

resource "aws_ecr_repository" "gateway" {
  name                 = "${var.name}-gateway"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false
  tags                 = local.tags
}

output "gateway_repository" {
  value = aws_ecr_repository.gateway.repository_url
}
