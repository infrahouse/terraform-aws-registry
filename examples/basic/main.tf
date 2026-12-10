provider "aws" {
  region = var.region
}

module "registry" {
  source  = "registry.infrahouse.com/infrahouse/registry/aws"
  version = "2.1.0"

  providers = {
    aws = aws
  }

  environment = var.environment

  # The ALB goes to the public subnets, the ECS container instances to the private ones.
  subnets_frontend = var.subnets_frontend
  subnets_backend  = var.subnets_backend

  # The registry is published as registry.<zone name>.
  zone_id = var.zone_id

  # Module archives are replicated to this region.
  replication_region = var.replication_region

  # Cognito emails each user a temporary password and adds them to the admin group.
  cognito_users = var.cognito_users

  # CloudWatch alarms of the load balancer and the ECS service go to these addresses.
  alarm_emails = var.alarm_emails
}
