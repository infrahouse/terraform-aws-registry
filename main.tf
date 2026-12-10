# Add your main resources here
module "ecs" {
  source = "registry.infrahouse.com/infrahouse/ecs/aws"
  # 7.0.0 and later give the hosts' role AWS's AmazonEC2ContainerServiceforEC2Role instead of ecs:* on every
  # resource, so a host can't read, stop or delete other services' tasks in the account.
  version = "8.5.2"
  providers = {
    aws     = aws
    aws.dns = aws
  }
  asg_subnets = var.subnets_backend
  # When ami_id is null, terraform-aws-ecs launches the hosts from the newest Amazon Linux 2023 ECS-optimized image.
  ami_id = var.ami_id
  dns_names = [
    var.registry_hostname
  ]
  docker_image              = "pacovk/tapir:0.7.0"
  load_balancer_subnets     = var.subnets_frontend
  service_name              = local.service_name
  environment               = var.environment
  zone_id                   = var.zone_id
  alarm_emails              = var.alarm_emails
  enable_container_insights = true
  enable_cloudwatch_logs    = true
  # The bucket with the load balancer's access logs replicates to the same region as the module archives.
  replication_region = var.replication_region
  task_min_count     = var.task_min_count
  task_max_count     = var.task_max_count
  # terraform-aws-ecs 7.0.0 lowered the default from 80 to 60. Keep the target the registry scales on.
  autoscaling_target_cpu_usage      = 80
  on_demand_base_capacity           = var.on_demand_base_capacity
  healthcheck_response_code_matcher = "302"
  container_memory                  = "256"
  container_healthcheck_command     = "/usr/bin/pkill -0 java || exit 1"
  access_log_force_destroy          = var.access_log_force_destroy
  # terraform-aws-ecs names its log groups /ecs/<environment>/<service_name> by default. Until the module passed
  # environment, every registry got ECS's default environment, "development", in those names. Keep them: a new
  # name replaces the log groups and deletes the logs in them.
  cloudwatch_log_group = "/ecs/development/${local.service_name}"
  task_environment_variables = [
    {
      name : "AUTH_ENDPOINT"
      value : local.cognito_issuer
    },
    {
      name : "AUTH_CLIENT_ID"
      value : aws_cognito_user_pool_client.this.id
    },
    {
      name : "AUTH_ROLE_SOURCE"
      value : "idtoken"
    },
    {
      name : "QUARKUS_OIDC_ROLES_SOURCE"
      value : "idtoken"
    },
    {
      name : "QUARKUS_OIDC_ROLES_ROLE_CLAIM_PATH"
      value : "cognito:groups"
    },
    {
      name : "QUARKUS_OIDC_AUTHENTICATION_FORCE_REDIRECT_HTTPS_SCHEME"
      value : true
    },
    {
      name : "AWS_REGION",
      value : data.aws_region.current.region
    },
    {
      name : "STORAGE_CONFIG"
      value : "s3"
    },
    {
      name : "S3_STORAGE_BUCKET_NAME"
      value : module.terraform-registry-bucket.bucket_name
    },
    {
      name : "S3_STORAGE_BUCKET_REGION"
      value : data.aws_region.current.region
    },
    {
      name : "REGISTRY_HOSTNAME"
      value : "registry.${data.aws_route53_zone.zone.name}"
    },
    {
      name : "REGISTRY_PORT"
      value : 443
    },
    {
      name : "BACKEND_TABLE_MODULES"
      value : aws_dynamodb_table.registry_tables["Modules"].name
    },
    {
      name : "BACKEND_TABLE_PROVIDER"
      value : aws_dynamodb_table.registry_tables["Providers"].name
    },
    {
      name : "BACKEND_TABLE_REPORTS"
      value : aws_dynamodb_table.registry_tables["Reports"].name
    },
    {
      name : "BACKEND_TABLE_DEPLOY_KEYS"
      value : aws_dynamodb_table.registry_tables["DeployKeys"].name
    }
  ]
  task_secrets = [
    {
      name : "AUTH_CLIENT_SECRET"
      valueFrom : module.registry_client_secret.secret_arn
    },
  ]
  container_command = [
    "-Dquarkus.http.host=0.0.0.0",
    "-Dquarkus.http.cors=true",
    "-Dquarkus.http.cors.origins=${local.registry_url}",
    "-jar",
    "/tf/registry/tapir.jar"
  ]
  task_role_arn = aws_iam_role.registry-node.arn
  tags          = local.default_module_tags
}
