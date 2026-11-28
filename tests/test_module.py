import json
import time
from os import path as osp
from typing import Dict, List

import pytest
from botocore.client import BaseClient
from pytest_infrahouse import terraform_apply

from tests.conftest import (
    LOG,
)
from tests.helpers import ENVIRONMENT, SERVICE_NAME, prepare_registry_root

AL2023_ECS_AMI_PREFIX = "al2023-ami-ecs-hvm-"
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
):
    terraform_dir = osp.join("test_data", "registry")
    prepare_registry_root(
        terraform_dir,
        aws_provider_version,
        aws_region,
        service_network,
        subzone,
        test_role_arn,
    )

    with terraform_apply(
        terraform_dir,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        LOG.info(json.dumps(tf_output, indent=4))
        cleanup_ecs_task_definitions(SERVICE_NAME)

        asg_name = tf_output["asg_name"]["value"]
        instance_ids = get_asg_instance_ids(autoscaling_client, asg_name)
        assert instance_ids, f"Auto Scaling group {asg_name} has no instances"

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
