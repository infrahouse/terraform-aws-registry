variable "access_log_force_destroy" {
  description = "Destroy S3 bucket with access logs even if non-empty"
  type        = bool
  default     = false
}

variable "alarm_emails" {
  description = <<-EOT
    Email addresses that get the CloudWatch alarms of the registry's load balancer and hosts: high latency, low
    success rate, unhealthy hosts, high CPU. AWS SNS emails each address a confirmation link; until someone follows
    it, that address gets no alarms.
  EOT
  type        = list(string)

  validation {
    condition     = length(var.alarm_emails) > 0
    error_message = "alarm_emails must list at least one email address, for example [\"ops@example.com\"]."
  }

  validation {
    condition = alltrue([
      for email in var.alarm_emails : can(regex("^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\\.[a-zA-Z]{2,}$", email))
    ])
    error_message = <<-EOT
      alarm_emails must hold email addresses only, such as "ops@example.com". Got: ${jsonencode(var.alarm_emails)}
    EOT
  }
}

variable "ami_id" {
  description = <<-EOT
    Image ID for the ECS hosts, for example one read from an SSM parameter. It must be an ECS-optimized
    Amazon Linux 2023 image or one built from it: the hosts need its ECS agent and Docker.
    Null launches the hosts from the newest ECS-optimized Amazon Linux 2023 image that AWS publishes.
  EOT
  type        = string
  default     = null

  validation {
    condition     = var.ami_id == null ? true : can(regex("^ami-([0-9a-f]{8}|[0-9a-f]{17})$", var.ami_id))
    error_message = <<-EOT
      ami_id must be an EC2 image ID: "ami-" and 8 or 17 lowercase hex digits, such as "ami-0123456789abcdef0".
      Got: ${jsonencode(var.ami_id)}. Leave ami_id null to use the newest ECS-optimized Amazon Linux 2023 image.
    EOT
  }
}

variable "cognito_users" {
  description = "List of Cognito users to create with email, full name, and password"
  type = list(
    object(
      {
        email     = string
        full_name = string
      }
    )
  )
}

variable "environment" {
  description = "Environment name (e.g., development, staging, production)"
  type        = string
}

variable "on_demand_base_capacity" {
  description = "Minimum number of on-demand instances in the Auto Scaling Group"
  type        = number
  default     = 1
}

variable "subnets_backend" {
  description = "List of subnet IDs for ECS instances and backend services"
  type        = list(string)
}

variable "subnets_frontend" {
  description = "List of subnet IDs for the load balancer"
  type        = list(string)
}

variable "tags" {
  description = "Additional tags to apply to all resources"
  type        = map(string)
  default     = {}
}

variable "zone_id" {
  description = "Route53 hosted zone ID for DNS records"
  type        = string
}

variable "task_min_count" {
  description = "Minimum number of ECS tasks to run"
  type        = number
  default     = 2
}

variable "task_max_count" {
  description = "Maximum number of ECS tasks to run"
  type        = number
  default     = 10
}

variable "terraform_modules" {
  description = "List of GitHub repository names that host Terraform modules for which to create registry client IAM roles. E.g. terraform-aws-actions-runner"
  type        = list(string)
  default     = []
}

variable "gh_org_name" {
  description = "GitHub organization name that owns the Terraform module repositories"
  type        = string
  default     = "infrahouse"
}

variable "registry_hostname" {
  description = "Hostname for the Terraform registry (will be combined with the Route53 zone)"
  type        = string
  default     = "registry"
}

variable "service_name" {
  description = "Name of the service"
  type        = string
  default     = "terraform-registry"
}

variable "replication_region" {
  description = <<-EOT
    AWS region for the cross-region replica of the bucket with module archives, for example "us-east-1".
    Must differ from the region the registry runs in.
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z]{2}(-[a-z]+)+-[0-9]+$", var.replication_region))
    error_message = <<-EOT
      replication_region must be an AWS region name such as "us-east-1". Got: ${var.replication_region}
    EOT
  }

  validation {
    condition     = var.replication_region != data.aws_region.current.region
    error_message = <<-EOT
      replication_region must differ from the region the registry runs in (${data.aws_region.current.region}).
      Pick another region for the replica, for example "us-east-1" or "us-west-2".
    EOT
  }
}
