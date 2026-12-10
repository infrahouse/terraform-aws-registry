import json
import time
from os import path as osp
from typing import Dict, List, Optional

import pytest
from botocore.client import BaseClient
from pytest_infrahouse import terraform_apply

from tests.conftest import (
    LOG,
)
from tests.helpers import (
    ENVIRONMENT,
    SERVICE_NAME,
    ArchiveBuckets,
    ContainerInsightsLogGroup,
    EcsImages,
    prepare_registry_root,
)
from tests.host_role import HostRoles
from tests.tapir import Tapir

AL2023_ECS_AMI_PREFIX = "al2023-ami-ecs-hvm-"

# The module test_module publishes and downloads.
TEST_MODULE = "infrahouse/registry-test/aws"
CONTAINER_INSTANCE_TIMEOUT = 900
CONTAINER_INSTANCE_POLL_INTERVAL = 15


def get_asg_instance_ids(autoscaling_client: BaseClient, asg_name: str) -> List[str]:
    """
    List the EC2 instances in an Auto Scaling group.

    :param autoscaling_client: Boto3 Auto Scaling client.
    :param asg_name: Name of the Auto Scaling group.
    :return: Instance ids, in any lifecycle state.
    :raise LookupError: If the Auto Scaling group does not exist.
    """
    groups = autoscaling_client.describe_auto_scaling_groups(
        AutoScalingGroupNames=[asg_name]
    )["AutoScalingGroups"]
    if not groups:
        raise LookupError(f"Auto Scaling group {asg_name} not found")
    return [instance["InstanceId"] for instance in groups[0]["Instances"]]


def get_image_names(ec2_client: BaseClient, instance_ids: List[str]) -> Dict[str, str]:
    """
    Find the name of the AMI each instance was launched from.

    :param ec2_client: Boto3 EC2 client.
    :param instance_ids: Instance ids to look up.
    :return: Map of instance id to AMI name.
    """
    reservations = ec2_client.describe_instances(InstanceIds=instance_ids)[
        "Reservations"
    ]
    image_ids = {
        instance["InstanceId"]: instance["ImageId"]
        for reservation in reservations
        for instance in reservation["Instances"]
    }
    images = ec2_client.describe_images(ImageIds=sorted(set(image_ids.values())))[
        "Images"
    ]
    names = {image["ImageId"]: image["Name"] for image in images}
    return {instance_id: names[image_id] for instance_id, image_id in image_ids.items()}


def get_instance_tags(
    ec2_client: BaseClient, instance_ids: List[str]
) -> Dict[str, Dict[str, str]]:
    """
    Read the tags of EC2 instances.

    :param ec2_client: Boto3 EC2 client.
    :param instance_ids: Instance ids to look up.
    :return: Map of instance id to its tags, as a map of key to value.
    """
    reservations = ec2_client.describe_instances(InstanceIds=instance_ids)[
        "Reservations"
    ]
    return {
        instance["InstanceId"]: {
            tag["Key"]: tag["Value"] for tag in instance.get("Tags", [])
        }
        for reservation in reservations
        for instance in reservation["Instances"]
    }


def wait_for_container_instances(
    ecs_client: BaseClient,
    cluster: str,
    instance_ids: List[str],
    timeout: int = CONTAINER_INSTANCE_TIMEOUT,
    poll_interval: int = CONTAINER_INSTANCE_POLL_INTERVAL,
) -> List[str]:
    """
    Wait until at least one of the given EC2 instances is an active container instance
    of the cluster with a connected ECS agent.

    :param ecs_client: Boto3 ECS client.
    :param cluster: ECS cluster name.
    :param instance_ids: EC2 instance ids that are expected to join the cluster.
    :param timeout: How long to wait, in seconds.
    :param poll_interval: Seconds between checks.
    :return: Ids of the instances that joined the cluster.
    :raise TimeoutError: If none of the instances joined the cluster in time.
    """
    deadline = time.monotonic() + timeout
    while True:
        arns = ecs_client.list_container_instances(cluster=cluster, status="ACTIVE")[
            "containerInstanceArns"
        ]
        container_instances = (
            ecs_client.describe_container_instances(
                cluster=cluster, containerInstances=arns
            )["containerInstances"]
            if arns
            else []
        )
        registered = [
            container_instance["ec2InstanceId"]
            for container_instance in container_instances
            if container_instance["agentConnected"]
            and container_instance["ec2InstanceId"] in instance_ids
        ]
        if registered:
            return registered
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"None of {instance_ids} joined ECS cluster {cluster} in {timeout} seconds"
            )
        LOG.info(
            "Waiting for %s to join ECS cluster %s: %d active container instance(s), none of them ours yet",
            instance_ids,
            cluster,
            len(container_instances),
        )
        time.sleep(poll_interval)


class HostImages:
    """
    The images of the registry's hosts: the one in the launch template of their Auto Scaling group,
    and the ones the instances were launched from.
    """

    def __init__(
        self, autoscaling_client: BaseClient, ec2_client: BaseClient, asg_name: str
    ):
        """
        :param autoscaling_client: Boto3 Auto Scaling client.
        :param ec2_client: Boto3 EC2 client.
        :param asg_name: Name of the Auto Scaling group.
        """
        self._autoscaling_client = autoscaling_client
        self._ec2_client = ec2_client
        self._asg_name = asg_name

    def instance_image_ids(self, instance_ids: List[str]) -> Dict[str, str]:
        """
        Find the image each instance was launched from.

        :param instance_ids: Instance ids to look up.
        :return: Map of instance id to image ID.
        """
        reservations = self._ec2_client.describe_instances(InstanceIds=instance_ids)[
            "Reservations"
        ]
        return {
            instance["InstanceId"]: instance["ImageId"]
            for reservation in reservations
            for instance in reservation["Instances"]
        }

    def launch_template_image_id(self) -> str:
        """
        Find the image in the launch template version that the Auto Scaling group launches instances from.

        :return: Image ID.
        :raise LookupError: If the Auto Scaling group does not exist.
        """
        groups = self._autoscaling_client.describe_auto_scaling_groups(
            AutoScalingGroupNames=[self._asg_name]
        )["AutoScalingGroups"]
        if not groups:
            raise LookupError(f"Auto Scaling group {self._asg_name} not found")
        # website-pod uses a mixed instances policy when on_demand_base_capacity is set, as the registry does.
        policy = groups[0].get("MixedInstancesPolicy")
        template = (
            policy["LaunchTemplate"]["LaunchTemplateSpecification"]
            if policy
            else groups[0]["LaunchTemplate"]
        )
        versions = self._ec2_client.describe_launch_template_versions(
            LaunchTemplateId=template["LaunchTemplateId"],
            Versions=[template["Version"]],
        )["LaunchTemplateVersions"]
        return versions[0]["LaunchTemplateData"]["ImageId"]


@pytest.mark.parametrize("pass_ami_id", [False, True], ids=["default-image", "ami-id"])
@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
def test_module(
    service_network,
    aws_region,
    keep_after,
    test_role_arn,
    subzone,
    cleanup_ecs_task_definitions,
    boto3_session,
    autoscaling_client,
    ec2_client,
    aws_provider_version,
    pass_ami_id,
):
    """
    Deploy a registry, check its hosts, and publish and download a module.

    With ``ami_id`` unset, the hosts run the newest ECS-optimized Amazon Linux 2023 image, as before the
    input existed. With ``ami_id``, they run the image it names. The test passes the second-newest image,
    read at test time: the default lookup picks the newest one, so passing that would prove nothing.

    The hosts' role has no ``ecs:*``: IAM's policy simulator denies it other clusters' tasks and services.
    """
    images = EcsImages(ec2_client)
    newest_before_apply = images.newest()
    ami_id: Optional[str] = None
    if pass_ami_id:
        ami_id = images.previous()
        assert (
            ami_id != newest_before_apply
        ), f"{ami_id} is the image the default lookup picks"
        LOG.info(
            "Passing ami_id = %s; the newest image is %s", ami_id, newest_before_apply
        )

    terraform_dir = osp.join("test_data", "registry")
    prepare_registry_root(
        terraform_dir,
        aws_provider_version,
        aws_region,
        service_network,
        subzone,
        test_role_arn,
        extra_tfvars={"ami_id": ami_id},
    )
    ContainerInsightsLogGroup(
        boto3_session.client("logs", region_name=aws_region), SERVICE_NAME
    ).delete_leftover()

    with terraform_apply(
        terraform_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        archives = ArchiveBuckets(
            boto3_session, aws_region, tf_output["bucket_name"]["value"]
        )
        # The module published below stays in the archive bucket, which Terraform won't delete with it.
        with archives.emptied_on_exit(enabled=not keep_after):
            LOG.info(json.dumps(tf_output, indent=4))
            cleanup_ecs_task_definitions(SERVICE_NAME)

            asg_name = tf_output["asg_name"]["value"]
            instance_ids = get_asg_instance_ids(autoscaling_client, asg_name)
            assert instance_ids, f"Auto Scaling group {asg_name} has no instances"

            host_images = HostImages(autoscaling_client, ec2_client, asg_name)
            launch_template_image = host_images.launch_template_image_id()
            if pass_ami_id:
                expected_images = {ami_id}
            else:
                # If AWS publishes an image while the test runs, the lookup may have picked either one.
                expected_images = {newest_before_apply, images.newest()}
            assert (
                launch_template_image in expected_images
            ), f"The launch template of {asg_name} has {launch_template_image}, expected one of {expected_images}"
            for instance_id, image_id in host_images.instance_image_ids(
                instance_ids
            ).items():
                assert (
                    image_id == launch_template_image
                ), f"{instance_id} runs {image_id}, not {launch_template_image}"

            # Amazon Linux 2 is discontinued. The hosts must run the AL2023 ECS-optimized AMI.
            image_names = get_image_names(ec2_client, instance_ids)
            LOG.info("AMIs of the ECS container instances: %s", image_names)
            for instance_id, image_name in image_names.items():
                assert image_name.startswith(
                    AL2023_ECS_AMI_PREFIX
                ), f"{instance_id} runs {image_name}, not an {AL2023_ECS_AMI_PREFIX}* image"

            # The hosts belong to the caller's environment, not to terraform-aws-ecs's default one.
            instance_tags = get_instance_tags(ec2_client, instance_ids)
            for instance_id, tags in instance_tags.items():
                assert (
                    tags.get("environment") == ENVIRONMENT
                ), f"{instance_id} has environment tag {tags.get('environment')!r}, not {ENVIRONMENT!r}"

            # A host on a new OS that boots but never joins the cluster can't run Tapir.
            registered = wait_for_container_instances(
                boto3_session.client("ecs", region_name=aws_region),
                cluster=SERVICE_NAME,
                instance_ids=instance_ids,
            )
            LOG.info("Container instances in cluster %s: %s", SERVICE_NAME, registered)

            # Whoever controls a host, or a container on it, gets the hosts' role. It must not reach other
            # services in the account.
            roles = HostRoles(
                boto3_session, aws_region, SERVICE_NAME
            ).assert_cant_touch_other_clusters()
            LOG.info("The hosts' roles %s can't touch other clusters", roles)

            # The registry answers, publishes and serves a module.
            registry = Tapir(
                tf_output["registry_url"]["value"],
                boto3_session.client("dynamodb", region_name=aws_region),
            )
            registry.wait_until_answering()
            version = f"0.1.{int(time.time())}"
            archive = Tapir.module_archive(f"published by test_module at {version}")
            registry.publish(TEST_MODULE, version, archive)
            assert version in registry.versions(
                TEST_MODULE
            ), f"{registry.versions(TEST_MODULE)} lacks {version} after publishing it"
            assert (
                registry.download(TEST_MODULE, version) == archive
            ), f"{TEST_MODULE} {version} downloads other bytes than were published"
