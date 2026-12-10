"""
Setup shared by the tests that deploy a registry: prepare a test root module,
run Terraform in it, and look up the images the hosts can run.
"""

import json
import os
import time
from contextlib import contextmanager
from os import path as osp
from shutil import rmtree
from subprocess import PIPE, STDOUT, CompletedProcess, run
from textwrap import dedent
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from boto3 import Session
from botocore.client import BaseClient
from botocore.exceptions import ClientError

from tests.conftest import LOG

# The module's default service_name. terraform-aws-ecs names the ECS cluster after it.
SERVICE_NAME = "terraform-registry"

# The test roots' environment. It isn't terraform-aws-ecs's default, "development", so the
# tests can tell whether the module passes environment to the ECS module.
ENVIRONMENT = "testing"


def replica_region_for(aws_region: str) -> str:
    """
    Pick a region for the archive replica: it must differ from the registry's.

    :param aws_region: Region the test deploys the registry to.
    :return: Region for ``replication_region``.
    """
    return "us-west-1" if aws_region == "us-east-1" else "us-east-1"


def prepare_registry_root(
    terraform_dir: str,
    aws_provider_version: str,
    aws_region: str,
    service_network: Dict,
    subzone: Dict,
    test_role_arn: Optional[str],
    generated: Iterable[str] = (),
    extra_tfvars: Optional[Dict] = None,
) -> None:
    """
    Make a test root module ready for ``terraform init``.

    Remove what an earlier run left, write ``terraform.tf`` with the AWS provider version, and
    write ``terraform.tfvars`` with :data:`ENVIRONMENT`, and the network and the DNS zone from the
    pytest-infrahouse fixtures.
    State files stay: ``terraform destroy`` from an earlier run needs them.

    :param terraform_dir: Path to the test root module.
    :param aws_provider_version: AWS provider version constraint.
    :param aws_region: Region to deploy to.
    :param service_network: Output of the ``service_network`` fixture.
    :param subzone: Output of the ``subzone`` fixture.
    :param test_role_arn: Role for Terraform to assume, if any.
    :param generated: Names of other files the test writes into the root, to remove.
    :param extra_tfvars: More variables for ``terraform.tfvars``.
    """
    for name in (".terraform", ".terraform.lock.hcl", *generated):
        file_path = osp.join(terraform_dir, name)
        if osp.isdir(file_path):
            rmtree(file_path)
        elif osp.isfile(file_path):
            os.remove(file_path)

    with open(osp.join(terraform_dir, "terraform.tf"), "w", encoding="utf-8") as fp:
        fp.write(dedent(f"""\
                terraform {{
                  required_version = "~> 1.5"
                  //noinspection HILUnresolvedReference
                  required_providers {{
                    aws = {{
                      source  = "hashicorp/aws"
                      version = "{aws_provider_version}"
                    }}
                  }}
                }}
                """))

    tfvars = {
        "region": aws_region,
        "environment": ENVIRONMENT,
        "zone_id": subzone["subzone_id"]["value"],
        "frontend_subnets": service_network["subnet_public_ids"]["value"],
        "backend_subnets": service_network["subnet_private_ids"]["value"],
        "role_arn": test_role_arn,
        **(extra_tfvars or {}),
    }
    with open(osp.join(terraform_dir, "terraform.tfvars"), "w", encoding="utf-8") as fp:
        # An HCL value accepts JSON syntax, so each value is written as JSON.
        for name, value in tfvars.items():
            if value is not None:
                fp.write(f"{name} = {json.dumps(value)}\n")

    # make lint runs terraform fmt -check -recursive, which also reads the generated files.
    terraform(terraform_dir, "fmt", "terraform.tf", "terraform.tfvars")


def terraform(terraform_dir: str, *args: str, check: bool = True) -> CompletedProcess:
    """
    Run a terraform subcommand, log its output and return the result.

    :param terraform_dir: Path to the test root module.
    :param args: Terraform subcommand and its arguments.
    :param check: Raise if terraform exits with non-zero.
    :return: The finished process; ``stdout`` holds stdout and stderr together.
    :raise CalledProcessError: If ``check`` is true and terraform exits with non-zero.
    """
    LOG.info("terraform %s", " ".join(args))
    result = run(
        ["terraform", *args],
        cwd=terraform_dir,
        stdout=PIPE,
        stderr=STDOUT,
        text=True,
        check=False,
    )
    LOG.info("%s", result.stdout)
    if check:
        result.check_returncode()
    return result


class EcsImages:
    """
    The images that terraform-aws-ecs picks from when ``ami_id`` is null: ECS-optimized Amazon Linux 2023 x86_64
    images published by Amazon. It picks the newest one.

    The filters are those of ``data "aws_ami" "ecs"`` in terraform-aws-ecs 6.1.0 and 8.5.2, which are the same.
    """

    OWNER = "591542846629"  # Amazon's account that publishes the ECS-optimized images
    FILTERS = [
        {"Name": "name", "Values": ["al2023-ami-ecs-hvm-*"]},
        {"Name": "architecture", "Values": ["x86_64"]},
        {"Name": "virtualization-type", "Values": ["hvm"]},
    ]

    def __init__(self, ec2_client: BaseClient):
        """
        :param ec2_client: Boto3 EC2 client in the region the registry runs in.
        """
        self._ec2_client = ec2_client

    def newest(self) -> str:
        """
        Find the image that terraform-aws-ecs launches the hosts from when ``ami_id`` is null.

        :return: Image ID.
        """
        return self._newest_first()[0]

    def previous(self) -> str:
        """
        Find the second-newest image: a real ECS image that the default lookup doesn't pick.

        :return: Image ID.
        :raise LookupError: If Amazon publishes fewer than two images in the region.
        """
        image_ids = self._newest_first()
        if len(image_ids) < 2:
            raise LookupError(
                f"Expected at least two ECS images, found {len(image_ids)}"
            )
        return image_ids[1]

    def _newest_first(self) -> List[str]:
        """
        List the images, newest first, as Terraform's ``most_recent`` orders them: by creation date.

        :return: Image IDs.
        :raise LookupError: If there are none.
        """
        images = [
            image
            for page in self._ec2_client.get_paginator("describe_images").paginate(
                Owners=[self.OWNER], Filters=self.FILTERS
            )
            for image in page["Images"]
        ]
        if not images:
            raise LookupError(f"No images owned by {self.OWNER} match {self.FILTERS}")
        images.sort(key=lambda image: image["CreationDate"], reverse=True)
        return [image["ImageId"] for image in images]


class ContainerInsightsLogGroup:
    """
    The log group Container Insights writes a cluster's performance events to.
    ECS creates it when the cluster first reports, unless Terraform has.
    """

    CREATE_TIMEOUT = 900
    POLL_INTERVAL = 15

    def __init__(self, logs_client: BaseClient, cluster: str):
        """
        :param logs_client: Boto3 CloudWatch Logs client in the region the registry runs in.
        :param cluster: Name of the ECS cluster.
        """
        self._logs_client = logs_client
        self._cluster = cluster

    # --- Public properties ---

    @property
    def name(self) -> str:
        """
        :return: ``/aws/ecs/containerinsights/<cluster>/performance``.
        """
        return f"/aws/ecs/containerinsights/{self._cluster}/performance"

    # --- Public methods ---

    def delete_leftover(self) -> None:
        """
        Delete the log group if an earlier test left it behind.

        terraform-aws-ecs 8.5.1 and earlier, the registry's 2.1.0 and earlier
        among them, could destroy the group before the cluster; ECS then
        recreated it outside Terraform's state. This checkout creates the
        group, and fails if it exists.
        """
        if self.exists():
            LOG.info("Deleting %s, left by an earlier test", self.name)
            self._logs_client.delete_log_group(logGroupName=self.name)

    def exists(self) -> bool:
        """
        :return: True if the log group exists.
        """
        groups = self._logs_client.describe_log_groups(logGroupNamePrefix=self.name)[
            "logGroups"
        ]
        return any(group["logGroupName"] == self.name for group in groups)

    def wait_until_created(
        self, timeout: int = CREATE_TIMEOUT, poll_interval: int = POLL_INTERVAL
    ) -> None:
        """
        Wait until ECS creates the log group.

        :param timeout: How long to wait, in seconds.
        :param poll_interval: Seconds between checks.
        :raise TimeoutError: If the log group doesn't appear in time.
        """
        deadline = time.monotonic() + timeout
        while not self.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"ECS didn't create {self.name} in {timeout} seconds"
                )
            LOG.info("Waiting for ECS to create %s", self.name)
            time.sleep(poll_interval)
        LOG.info("%s exists", self.name)

    def write_import(self, terraform_dir: str, file_name: str, address: str) -> None:
        """
        Write an ``import`` block for the log group into a root module, as a
        caller does when upgrading.

        :param terraform_dir: Path to the root module.
        :param file_name: Name of the file to write, in ``terraform_dir``.
        :param address: Address of the log group's resource.
        """
        with open(osp.join(terraform_dir, file_name), "w", encoding="utf-8") as fp:
            fp.write(f'import {{\n  to = {address}\n  id = "{self.name}"\n}}\n')
        # make lint runs terraform fmt -check -recursive, which also reads this generated file.
        terraform(terraform_dir, "fmt", file_name)

    # --- Public static methods ---

    @staticmethod
    def remove_import(terraform_dir: str, file_name: str) -> None:
        """
        Remove the ``import`` block that :meth:`write_import` wrote, if any.

        :param terraform_dir: Path to the root module.
        :param file_name: Name of the file :meth:`write_import` wrote.
        """
        file_path = osp.join(terraform_dir, file_name)
        if osp.isfile(file_path):
            os.remove(file_path)


class ArchiveBuckets:
    """
    The bucket with module archives and its replica, if any.

    The module never lets Terraform delete them while they hold objects, so a
    test that publishes a module empties them before ``terraform destroy``.
    It waits for S3 to replicate what was published first: a version that
    reaches the replica after the replica is emptied would fail the destroy.
    """

    REPLICATION_TIMEOUT = 900
    POLL_INTERVAL = 15

    def __init__(self, boto3_session: Session, aws_region: str, bucket_name: str):
        """
        :param boto3_session: Session in the test account.
        :param aws_region: Region of the archive bucket.
        :param bucket_name: Name of the archive bucket.
        """
        self._boto3_session = boto3_session
        self._aws_region = aws_region
        self._bucket_name = bucket_name

    # --- Public methods ---

    def empty(self) -> None:
        """
        Delete every object version and delete marker in the archive bucket
        and its replica, once replication of the archive bucket's objects has
        finished.

        :raise TimeoutError: If replication doesn't finish in time.
        """
        replica = self._replica()
        if replica:
            self._wait_for_replication()
        self._delete_versions(self._s3(self._aws_region), self._bucket_name)
        if replica:
            replica_name, replica_region = replica
            self._delete_versions(self._s3(replica_region), replica_name)

    @contextmanager
    def emptied_on_exit(self, enabled: bool) -> Iterator[None]:
        """
        Run a block, then :meth:`empty` the buckets, whether the block fails or not.

        :param enabled: Empty the buckets; false keeps them, as ``--keep-after`` does.
        """
        try:
            yield
        finally:
            if enabled:
                self.empty()

    # --- Private methods ---

    def _replica(self) -> Optional[Tuple[str, str]]:
        """
        Find the bucket the archive bucket replicates to.

        :return: Its name and region, or None if the archive bucket doesn't replicate.
        """
        s3_client = self._s3(self._aws_region)
        try:
            rules = s3_client.get_bucket_replication(Bucket=self._bucket_name)[
                "ReplicationConfiguration"
            ]["Rules"]
        except ClientError as err:
            if err.response["Error"]["Code"] == "ReplicationConfigurationNotFoundError":
                return None
            raise
        name = rules[0]["Destination"]["Bucket"].split(":::")[-1]
        # get_bucket_location says None for us-east-1.
        region = (
            s3_client.get_bucket_location(Bucket=name)["LocationConstraint"]
            or "us-east-1"
        )
        return name, region

    def _s3(self, region: str) -> BaseClient:
        return self._boto3_session.client("s3", region_name=region)

    def _wait_for_replication(self) -> None:
        """
        Wait until no object in the archive bucket is pending replication.

        :raise TimeoutError: If some still are after :attr:`REPLICATION_TIMEOUT` seconds.
        """
        s3_client = self._s3(self._aws_region)
        deadline = time.monotonic() + self.REPLICATION_TIMEOUT
        while True:
            pending = [
                item["Key"]
                for page in s3_client.get_paginator("list_objects_v2").paginate(
                    Bucket=self._bucket_name
                )
                for item in page.get("Contents", [])
                if s3_client.head_object(Bucket=self._bucket_name, Key=item["Key"]).get(
                    "ReplicationStatus"
                )
                == "PENDING"
            ]
            if not pending:
                return
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{pending} in {self._bucket_name} still pending replication "
                    f"after {self.REPLICATION_TIMEOUT} seconds"
                )
            LOG.info("Waiting for S3 to replicate %s", pending)
            time.sleep(self.POLL_INTERVAL)

    # --- Private static methods ---

    @staticmethod
    def _delete_versions(s3_client: BaseClient, bucket_name: str) -> None:
        """
        Delete every object version and delete marker in a bucket.

        :param s3_client: Boto3 S3 client in the bucket's region.
        :param bucket_name: The bucket.
        """
        for page in s3_client.get_paginator("list_object_versions").paginate(
            Bucket=bucket_name
        ):
            objects = [
                {"Key": item["Key"], "VersionId": item["VersionId"]}
                for item in page.get("Versions", []) + page.get("DeleteMarkers", [])
            ]
            if objects:
                s3_client.delete_objects(
                    Bucket=bucket_name, Delete={"Objects": objects, "Quiet": True}
                )
                LOG.info(
                    "Deleted %d object versions from %s", len(objects), bucket_name
                )
