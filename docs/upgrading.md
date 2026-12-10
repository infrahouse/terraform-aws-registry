# Upgrading

## To 3.0.0

3.0.0 moves from [infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs) 6.1.0 to 8.5.2. The ECS
hosts' IAM role loses `ecs:*` and `ec2:Describe*` on every resource. Until now, whoever controlled a host, or the
Tapir container on it, could read the commands of every ECS task in the account, and stop, scale or delete every
service. The ECS module now attaches AWS's `AmazonEC2ContainerServiceforEC2Role` instead: what the ECS agent needs.
See [Security](security.md#iam) for what the role still allows.

The upgrade needs two changes in your configuration.

### New Required Variable: `alarm_emails`

The ECS module requires addresses for the load balancer's CloudWatch alarms. AWS SNS emails each one a link to
confirm the subscription; until someone follows it, that address gets no alarms.

```hcl
module "registry" {
  source  = "registry.infrahouse.com/infrahouse/registry/aws"
  version = "3.0.0"

  # ...
  alarm_emails = ["ops@example.com"]
}
```

### Import the Container Insights Log Group

Container Insights is on for the registry's ECS cluster. Before 3.0.0, ECS created its log group,
`/aws/ecs/containerinsights/<service_name>/performance`, outside Terraform, with 1-day retention. The ECS module
now creates that group with 365-day retention, and the apply fails with `ResourceAlreadyExistsException` unless
Terraform imports the existing one. Add an `import` block to your root module for the upgrade, with your module
block's name in place of `registry`, and your `service_name` (`terraform-registry` by default):

```hcl
import {
  to = module.registry.module.ecs.aws_cloudwatch_log_group.container_insights[0]
  id = "/aws/ecs/containerinsights/terraform-registry/performance"
}
```

`import` blocks need Terraform 1.5 or later; the module needs `~> 1.9` anyway. After the apply the block does
nothing, and you can remove it.

### What the Plan Shows

The module's upgrade test deploys 2.1.0, imports the log group as above, plans the upgrade and applies it. The
plan:

```text
Plan: 1 to import, 23 to add, 15 to change, 4 to destroy.
```

Nothing in this module's own resources changes: the archive bucket, its replica and versioning, the DynamoDB tables,
Cognito, the client secret, the task role and the registry client roles. Every change is in `module.ecs`.

**Replaced or destroyed: the CloudWatch agent daemon.** The ECS module runs a CloudWatch agent on each host that ships
the hosts' syslog and dmesg. infrahouse/ecs/aws 7.0.0, the release that drops `ecs:*`, gave the daemon separate task
and execution roles, and no input keeps the old ones:

- `aws_iam_role.cloudwatch_agent_task_role[0]` is replaced: its name prefix changes from `<service_name>-cw-agent-`
  to `<service_name>-cw-task-`.
- `aws_ecs_task_definition.cloudwatch_agent[0]` is replaced by a revision with the new roles and the agent's config
  in `/etc/ecs-cloudwatch-agent-config.json`.
- `aws_iam_role_policy_attachment.cloudwatch_policy_attachment[0]` and `ecs_task_execution_policy[0]` are destroyed:
  `CloudWatchAgentServerPolicy` moves to the new task role, and `AmazonECSTaskExecutionRolePolicy` to the new
  execution role, `<service_name>-cw-exec-`.

ECS then replaces the daemon's task on each host. Tapir, its task definition and its log groups don't change; the
hosts' syslog and dmesg stop for a moment on each host.

**Added:**

- `aws_iam_role_policy_attachment.ecs_instance_role`: AWS's `AmazonEC2ContainerServiceforEC2Role` on the hosts' role
- the CloudWatch agent's execution role and the two policy attachments above, on the new roles
- four CloudWatch alarms (target response time, success rate, unhealthy hosts, the hosts' CPU), an SNS topic, and a
  subscription for each address in `alarm_emails`
- for the load balancer's access-log bucket, `module.pod[0].module.access_log`: a replica bucket in
  `replication_region` with its policy, public access block and encryption; the replication role, its policy and the
  replication configuration; versioning on both buckets, which can't be undone; an explicit encryption configuration;
  and a lifecycle configuration that expires logs after 365 days

**Changed in place:**

- the Container Insights log group, once imported: retention from the 1 day ECS set to 365 days, and tags
- the hosts' instance profile policy: `ecs:*` and `ec2:Describe*` on every resource are gone. What stays, or comes
  from website-pod 6.4.0: log streams in the Tapir log group, `ec2:DescribeTags`, and Amazon Inspector's CIS session
  calls. `AmazonSSMManagedInstanceCore` stays attached.
- Tapir's ECS service: `force_delete` and timeouts only. Its task definition stays.
- the CloudWatch agent's ECS service: the new task definition and `force_delete`
- the load balancer: `drop_invalid_header_fields` turns on, so it drops HTTP headers with invalid names; and tags.
  Terraform's and `curl`'s requests are unaffected.
- the launch template: new user data (the ECS agent logs at `info`, not `debug`, and the CloudWatch agent's config
  moves) and an encrypted root volume. Its new version starts the Auto Scaling group's rolling instance refresh,
  which replaces the hosts one at a time.
- the Auto Scaling group: the new launch template version, and group metrics
- tags and descriptions of the ECS cluster, the security group rules, the access-log bucket and its policy, and the
  hosts' role

The load balancer, its listener and target group, the DNS records and the certificate stay. If your plan replaces or
destroys anything else, stop and open an issue.

## From 2.0.0: `environment` Reaches the ECS Hosts

The module now passes `environment` to [infrahouse/ecs/aws](https://github.com/infrahouse/terraform-aws-ecs).
Earlier releases didn't, so the ECS module and
[infrahouse/website-pod/aws](https://github.com/infrahouse/terraform-aws-website-pod) in it used their default,
`development`, whatever your `environment` is:

- Every resource of the ECS module was tagged `VantaNonProd = "true"`.
- The launch template, the load balancer, and the other resources of website-pod were tagged
  `environment = "development"`.
- So were the Auto Scaling group and the hosts, unless your AWS provider's `default_tags` set `environment`:
  website-pod lets the provider's default tags win on the Auto Scaling group, and the hosts take its tags.

If your `environment` is `development`, nothing changes. Otherwise, the plan updates tags in place on the
resources of the ECS module: `environment` becomes yours, and `VantaNonProd` becomes `false` if it is
`production` or `prod`. Nothing is deleted or replaced. The CloudWatch log groups keep their names,
`/ecs/development/<service_name>`, with `-syslog` and `-dmesg` (see [`environment`](configuration.md#environment)).

The ECS hosts are replaced. The launch template tags the hosts' volumes and network interfaces with the
environment, so it gets a new version, which starts the Auto Scaling group's rolling instance refresh. The refresh
replaces every host, one at a time.

## To 2.0.0

### New Required Variable: `replication_region`

The module archive bucket now replicates to a second region.
[infrahouse/s3-bucket/aws](https://github.com/infrahouse/terraform-aws-s3-bucket) requires cross-region replication
since version 0.6.0, and the archives are the only copy of what was published, so the module turns it on rather
than opting out. The registry uses version 0.10.0 of the bucket module.

Pick a region other than the one the registry runs in:

```hcl
module "registry" {
  source  = "registry.infrahouse.com/infrahouse/registry/aws"
  version = "2.0.0"

  # ...
  replication_region = "us-east-1"
}
```

The module also needs Terraform `~> 1.9` now, because the bucket module does.

### What the Plan Shows

The module's upgrade test plans the upgrade from 0.5.0 and from 1.0.0:

| From  | Plan                                  | ECS hosts                            |
|-------|---------------------------------------|--------------------------------------|
| 1.0.0 | `9 to add, 2 to change, 0 to destroy` | kept                                 |
| 0.5.0 | `9 to add, 4 to change, 0 to destroy` | replaced with Amazon Linux 2023 ones |

Neither plan deletes or replaces anything. The bucket module, `module.terraform-registry-bucket`, changes the same
way from both releases. The plan adds:

- the replica bucket `aws_s3_bucket.replica[0]`, named `terraform-registry--replica<suffix>`, in
  `replication_region`, with its versioning, SSE-S3 encryption, public access block, and a bucket policy that
  denies requests without TLS
- the IAM role `s3-replication-<suffix>` and its policy `s3-replication`, which S3 replicates with
- versioning on the archive bucket, `aws_s3_bucket_versioning.enabled[0]`; 0.5.0 and 1.0.0 leave it unversioned.
  Turning on versioning can't be undone. S3 can only suspend it, and replication needs it enabled, so suspending it
  means giving up replication. From the upgrade on, an archive that is overwritten or deleted keeps its earlier
  version.
- the replication configuration, which copies every new archive and delete marker to the replica in the
  `STANDARD_IA` storage class

and updates in place:

- the archive bucket, `aws_s3_bucket.this`: only its `module_version` tag, from `0.2.0` to `0.10.0`
- the archive bucket's policy, which gains a statement denying KMS-encrypted uploads. Tapir 0.7.0 sets no
  encryption headers on uploads
  ([`buildModulePutRequest` and `buildProviderPutRequest`](https://github.com/PacoVK/tapir/blob/0.7.0/src/main/java/core/storage/aws/S3StorageRepository.java#L76-L112)
  set only the bucket, the key and, for modules, the content type), so they keep the bucket's default SSE-S3
  encryption and still work. Recheck this when the module moves to another Tapir image.

Only the upgrade from 0.5.0 replaces the ECS hosts, because it also brings in 1.0.0's move to Amazon Linux 2023. In
`module.ecs`, the launch template changes its `image_id` from the Amazon Linux 2 AMI to the Amazon Linux 2023 one,
and the Auto Scaling group moves to the new launch template version. Its rolling instance refresh replaces every
host with an Amazon Linux 2023 one, one at a time. 1.0.0 already runs the hosts on Amazon Linux 2023, so upgrading
from it changes nothing in `module.ecs`.

The archive bucket must not be replaced. If your plan deletes or replaces anything in
`module.terraform-registry-bucket`, stop and open an issue.

### Copy the Archives Published Before the Upgrade

S3 replicates only objects written after replication is turned on. To copy the archives that already exist, either
run an [S3 Batch Replication](https://docs.aws.amazon.com/AmazonS3/latest/userguide/s3-batch-replication-batch.html)
job for the bucket, or copy them with the AWS CLI after the upgrade is applied. `terraform console` reads the bucket
names from the module's `bucket_name` and `replica_bucket_name` outputs, so your root module doesn't need outputs of
its own. Replace `registry` with the name of your module block, and set the two regions to yours:

```bash
SOURCE=$(echo 'module.registry.bucket_name' | terraform console | tr -d '"')
REPLICA=$(echo 'module.registry.replica_bucket_name' | terraform console | tr -d '"')
SOURCE_REGION=us-west-2   # the region the registry runs in
REPLICA_REGION=us-east-1  # replication_region

aws s3 sync "s3://$SOURCE" "s3://$REPLICA" \
  --source-region "$SOURCE_REGION" --region "$REPLICA_REGION" \
  --storage-class STANDARD_IA
```

`STANDARD_IA` is the storage class replication writes in, so the copied archives match the replicated ones.
