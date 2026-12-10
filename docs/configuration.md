# Configuration

## Inputs

| Name | Type | Default | Required |
|------|------|---------|:--------:|
| [`environment`](#environment) | `string` | n/a | yes |
| [`subnets_frontend`](#subnets_frontend) | `list(string)` | n/a | yes |
| [`subnets_backend`](#subnets_backend) | `list(string)` | n/a | yes |
| [`zone_id`](#zone_id) | `string` | n/a | yes |
| [`cognito_users`](#cognito_users) | `list(object)` | n/a | yes |
| [`replication_region`](#replication_region) | `string` | n/a | yes |
| [`alarm_emails`](#alarm_emails) | `list(string)` | n/a | yes |
| [`registry_hostname`](#registry_hostname) | `string` | `"registry"` | no |
| [`service_name`](#service_name) | `string` | `"terraform-registry"` | no |
| [`task_min_count`](#task_min_count-and-task_max_count) | `number` | `2` | no |
| [`task_max_count`](#task_min_count-and-task_max_count) | `number` | `10` | no |
| [`on_demand_base_capacity`](#on_demand_base_capacity) | `number` | `1` | no |
| [`ami_id`](#ami_id) | `string` | `null` | no |
| [`terraform_modules`](#terraform_modules) | `list(string)` | `[]` | no |
| [`gh_org_name`](#gh_org_name) | `string` | `"infrahouse"` | no |
| [`access_log_force_destroy`](#access_log_force_destroy) | `bool` | `false` | no |
| [`tags`](#tags) | `map(string)` | `{}` | no |

### `environment`

Environment name such as `production` or `development`. It goes to the `environment` tag of every resource the
module creates, the ECS hosts included, and decides whether Vanta treats them as production: `production` and
`prod` set `VantaNonProd` to `false`. There is no default on purpose: you decide which environment a registry
belongs to.

The CloudWatch log groups don't take the environment: they are `/ecs/development/<service_name>`, with
`-syslog` and `-dmesg` for the hosts' logs, whatever `environment` is. Earlier releases didn't pass `environment`
to [infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs), which named the log groups after its
default environment, `development`. The module keeps that name, because a new name would replace the log groups
and delete their logs.

```hcl
environment = "production"
```

### `subnets_frontend`

Subnets for the internet-facing load balancer. They must be public subnets in at least two availability zones,
in a VPC with an internet gateway.

```hcl
subnets_frontend = module.network.subnet_public_ids
```

### `subnets_backend`

Subnets for the ECS container instances. Use private subnets with a route to a NAT gateway: the instances pull
the Tapir image from Docker Hub and call AWS APIs.

```hcl
subnets_backend = module.network.subnet_private_ids
```

### `zone_id`

ID of the Route 53 hosted zone where the module creates the registry's DNS record and validates the ACM
certificate. The zone must be in the same AWS account.

```hcl
zone_id = "Z1234567890ABC"
```

### `cognito_users`

People who can sign in to the Tapir web UI. For each entry the module creates a Cognito user with a random
temporary password and adds it to the `admin` group; Cognito emails the user the password.

```hcl
cognito_users = [
  {
    email     = "jane@example.com"
    full_name = "Jane Admin"
  },
  {
    email     = "john@example.com"
    full_name = "John Admin"
  },
]
```

Removing an entry deletes the user. Every user is an admin; the module has no read-only role, and reading
modules through the registry API needs no account at all.

### `replication_region`

Region for the cross-region replica of the bucket with module archives. Archives are the only copy of what was
published, so the module replicates each new one to a second bucket in this region. The region must differ from
the one the registry runs in.

Replication also turns on versioning of the archive bucket, and that can't be undone. S3 can only suspend
versioning, and replication needs it enabled, so suspending it means giving up replication. An archive that is
overwritten or deleted keeps its earlier version.

```hcl
replication_region = "us-east-1"
```

The bucket with the load balancer's access logs replicates to this region too, since 3.0.0:
[infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs) requires a replica for it. That turns on
versioning of the access-log bucket as well.

!!! note
    S3 replicates objects written after replication is turned on. When you upgrade an existing registry, the
    archives published before the upgrade are not copied — see [Upgrading](upgrading.md).

### `alarm_emails`

Email addresses for the CloudWatch alarms that [infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs)
sets on the registry's load balancer and hosts: high latency, a low rate of successful responses, unhealthy hosts,
high CPU on the hosts. At least one address is required.

AWS SNS emails each address a link to confirm its subscription. Until someone follows it, that address gets no
alarms, and nothing in Terraform shows it: the subscription stays `PendingConfirmation`.

```hcl
alarm_emails = ["ops@example.com"]
```

### `registry_hostname`

The host part of the registry's DNS name. Combined with the hosted zone it gives the registry URL:
`registry_hostname = "terraform"` in zone `example.com` publishes the registry at `https://terraform.example.com`.

!!! warning
    Module sources contain the registry hostname, for example `registry.example.com/example/key/aws`. Changing
    the hostname breaks every configuration that uses the old one.

### `service_name`

Name of the ECS service. It also prefixes the Cognito user pool, app client, and hosted UI domain, and is part of
the log group names. The Cognito domain prefix, `<service_name>-<region>`, must be unique across all AWS accounts
in the region; change `service_name` if the default is taken.

```hcl
service_name = "terraform-registry-2"
```

### `task_min_count` and `task_max_count`

Bounds for the number of Tapir tasks. The ECS service scales between them on average CPU utilization. Keep
`task_min_count` at 2 or more so a single failed task does not take the registry down.

```hcl
task_min_count = 2
task_max_count = 4
```

### `on_demand_base_capacity`

How many container instances in the Auto Scaling group must be on-demand. Every instance above this number is a
spot instance.

```hcl
on_demand_base_capacity = 2
```

### `ami_id`

The image the ECS hosts launch from. Leave it unset, and the hosts run the newest ECS-optimized Amazon Linux 2023
image (x86_64) that AWS publishes, which [infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs) looks
up. Set it to run an image of your own, for example one that carries Amazon Linux security fixes before AWS
publishes a new ECS-optimized image.

The image must be an ECS-optimized Amazon Linux 2023 image or one built from it: the hosts need its ECS agent and
Docker to join the cluster. It must be in the region the registry runs in and built for x86_64, like the hosts'
instance type. A value that isn't an image ID, `ami-` and 8 or 17 lowercase hex digits, fails the plan.

Image IDs differ between regions and change with every new image, so read the ID rather than write it down. This
example reads AWS's recommended ECS-optimized image from its public SSM parameter; a parameter that your own image
pipeline writes works the same way:

```hcl
data "aws_ssm_parameter" "ecs_image" {
  name = "/aws/service/ecs/optimized-ami/amazon-linux-2023/recommended/image_id"
}

module "registry" {
  # ...
  ami_id = data.aws_ssm_parameter.ecs_image.insecure_value
}
```

`insecure_value` holds the same ID as `value`, but isn't marked sensitive, so the plan shows which image the hosts
get. An image ID isn't a secret.

Changing the image gives the launch template a new version, and the Auto Scaling group's rolling instance refresh
replaces the hosts one at a time, as it does when AWS publishes a new image and `ami_id` is unset.

### `terraform_modules`

GitHub repositories that publish modules to the registry. For each one the module creates an IAM role,
`ih-tf-<repo>-github`, that a GitHub Actions workflow in `<gh_org_name>/<repo>` can assume through OIDC. The role
may only read items from the `DeployKeys` table.

```hcl
terraform_modules = [
  "terraform-aws-key",
  "terraform-aws-secret",
]
```

The account needs a GitHub OIDC identity provider before you add the first repository. See
[Getting Started](getting-started.md#step-4-publish-a-module) for the whole publishing setup.

### `gh_org_name`

GitHub organization that owns the repositories in `terraform_modules`.

```hcl
gh_org_name = "example"
```

### `access_log_force_destroy`

Set to `true` to let `terraform destroy` delete the load balancer's access log bucket even when it holds logs.
Useful for test environments; leave it `false` in production.

### `tags`

!!! warning
    Version 0.4.0 accepts this variable but does not apply it to any resource. Use the AWS provider's
    `default_tags` to tag the registry's resources until it does.

## Outputs

| Name | Description |
|------|-------------|
| `registry_url` | HTTPS URL of the registry, for example `https://registry.example.com` |
| `registry_client_role_arns` | Map of repository name to the ARN of its registry client role |
| `registry_client_role_names` | Map of repository name to the name of its registry client role |
| `bucket_name` | Name of the S3 bucket with module archives |
| `bucket_arn` | ARN of the S3 bucket with module archives |
| `replica_bucket_name` | Name of the bucket in `replication_region` with the replica of the module archives |
| `asg_name` | Name of the Auto Scaling group that runs the ECS container instances |

Pass a `registry_client_role_arns` value to `aws-actions/configure-aws-credentials` as `role-to-assume`:

```hcl
output "key_module_publisher_role" {
  value = module.registry.registry_client_role_arns["terraform-aws-key"]
}
```
