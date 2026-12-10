"""
Upgrade an existing registry from a released version to this checkout.

Terraform's ``init`` downloads modules from the registry, so a registry that
stops serving can't be fixed by reverting the upgrade. And the archive bucket
holds the only copy of every published module version. So the upgrade may
replace or destroy nothing but what a rolling refresh of the hosts replaces.
The test deploys the released module, publishes a module to it, points the
root module at this checkout, reads the plan, applies it, and downloads the
module again.
"""

import json
import os
from os import path as osp
from subprocess import PIPE, CalledProcessError, run
import time
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

import pytest
from botocore.client import BaseClient
from pytest_infrahouse import terraform_apply

from tests.conftest import LOG
from tests.helpers import (
    SERVICE_NAME,
    EcsImages,
    prepare_registry_root,
    replica_region_for,
    terraform,
)
from tests.host_role import HostRoles
from tests.tapir import Tapir

# Releases to upgrade from. aws-control-493370826424 runs 2.1.0, the latest
# release. 0.5.0 and 1.0.0 have no replication, so upgrading from them turns
# it on.
UPGRADE_FROM_VERSIONS = ["0.5.0", "1.0.0", "2.0.0", "2.1.0"]

# The first release that replicates the archives and takes replication_region.
FIRST_REPLICATING_VERSION = "2.0.0"

# The first release that runs the hosts on Amazon Linux 2023. It and later releases
# look up the hosts' image as this checkout does with ami_id unset, so upgrading
# from them must keep the image.
FIRST_AL2023_VERSION = "1.0.0"
LOCAL_SOURCE = 'source = "./../../"'

TERRAFORM_DIR = osp.join("test_data", "registry-upgrade")
MODULE_TF = "registry.tf"
IMPORT_TF = "import.tf"
PLAN_FILE = "tfplan"

# The module published to the released registry, and downloaded after the upgrade.
TEST_MODULE = "infrahouse/registry-test/aws"
PUBLISHED_VERSION = "0.1.0"

BUCKET_MODULE = "module.registry.module.terraform-registry-bucket"
ARCHIVE_BUCKET = f"{BUCKET_MODULE}.aws_s3_bucket.this"

# The ECS module and the modules in it.
ECS_MODULE = "module.registry.module.ecs"

# terraform-aws-ecs 7.12.0 and later manage the log group Container Insights
# writes to. ECS created it for the released registry, so the upgrade imports
# it, as docs/upgrading.md tells callers to.
CONTAINER_INSIGHTS_ADDRESS = (
    f"{ECS_MODULE}.aws_cloudwatch_log_group.container_insights[0]"
)

# What the upgrade may replace or destroy: what a rolling refresh of the hosts
# replaces. The launch template gets a new version, which is an update, and the
# Auto Scaling group replaces the instances, which aren't in Terraform's state.
# So nothing may be. A resource added here needs a reason in docs/upgrading.md.
ALLOWED_DELETES: FrozenSet[str] = frozenset()

# What the upgrade must keep whatever ALLOWED_DELETES says: the archives and
# their index, sign-in, the client secret, and the name, certificate and load
# balancer that clients reach the registry through.
KEPT_TYPES: FrozenSet[str] = frozenset(
    {
        "aws_s3_bucket",
        "aws_s3_bucket_versioning",
        "aws_dynamodb_table",
        "aws_cognito_user_pool",
        "aws_cognito_user_pool_client",
        "aws_cognito_user_pool_domain",
        "aws_cognito_user",
        "aws_cognito_user_group",
        "aws_cognito_user_in_group",
        "aws_secretsmanager_secret",
        "aws_secretsmanager_secret_version",
        "aws_lb",
        "aws_alb",
        "aws_lb_listener",
        "aws_alb_listener",
        "aws_lb_target_group",
        "aws_alb_target_group",
        "aws_route53_record",
        "aws_acm_certificate",
        "aws_acm_certificate_validation",
    }
)

# Replication must actually come on: the upgrade adds the replica and points
# the archive bucket at it, which needs versioning on the archive bucket.
BUCKET_MODULE_EXPECTED_CREATES: FrozenSet[str] = frozenset(
    {
        f"{BUCKET_MODULE}.aws_s3_bucket.replica[0]",
        f"{BUCKET_MODULE}.aws_s3_bucket_versioning.enabled[0]",
        f"{BUCKET_MODULE}.aws_s3_bucket_replication_configuration.this[0]",
    }
)


@pytest.mark.upgrade
@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
@pytest.mark.parametrize(
    "upgrade_from_version",
    UPGRADE_FROM_VERSIONS,
    ids=[f"from-{version}" for version in UPGRADE_FROM_VERSIONS],
)
def test_upgrade_keeps_serving(
    service_network: Dict,
    subzone: Dict,
    aws_region: str,
    keep_after: bool,
    test_role_arn: str,
    cleanup_ecs_task_definitions,
    boto3_session,
    ec2_client,
    aws_provider_version: str,
    upgrade_from_version: str,
) -> None:
    """
    Apply a released version, publish a module, switch to this checkout, plan
    the upgrade, apply it, and download the module.

    The plan may replace or destroy nothing outside :data:`ALLOWED_DELETES`,
    and nothing of :data:`KEPT_TYPES` at all. The archive bucket keeps its
    name. From 1.0.0 on, the hosts' image must not change: the test root
    leaves ``ami_id`` unset. Every change the plan has is logged.

    After the apply, the registry serves the module published before the
    upgrade, and the hosts' role has no ``ecs:*``: IAM's policy simulator
    denies it other clusters' tasks and services.

    This test, for each version, and ``test_module`` deploy registries with the
    same names (DynamoDB tables, DNS record), so with ``--keep-after`` run one
    of them at a time.
    """
    replication_region = replica_region_for(aws_region)
    prepare_registry_root(
        TERRAFORM_DIR,
        aws_provider_version,
        aws_region,
        service_network,
        subzone,
        test_role_arn,
        generated=(MODULE_TF, IMPORT_TF, PLAN_FILE),
        extra_tfvars={"replication_region": replication_region},
    )
    _write_module_tf(
        _registry_source(upgrade_from_version),
        with_replication=_replicates(upgrade_from_version),
    )
    images = EcsImages(ec2_client)
    newest_at_apply = images.newest()
    insights = ContainerInsightsLogGroup(
        boto3_session.client("logs", region_name=aws_region), SERVICE_NAME
    )

    with terraform_apply(
        TERRAFORM_DIR,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        cleanup_ecs_task_definitions(SERVICE_NAME)
        bucket_name = tf_output["bucket_name"]["value"]
        LOG.info("%s created archive bucket %s", upgrade_from_version, bucket_name)

        registry = Tapir(
            tf_output["registry_url"]["value"],
            boto3_session.client("dynamodb", region_name=aws_region),
        )
        registry.wait_until_answering()
        archive = Tapir.module_archive(f"published on {upgrade_from_version}")
        registry.publish(TEST_MODULE, PUBLISHED_VERSION, archive)

        # In a running registry, ECS created the group long ago. Wait for it here, so the plan imports it
        # rather than racing ECS to create it.
        insights.wait_until_created()
        _switch_to_local_source(upgrade_from_version, insights)
        result = terraform(
            TERRAFORM_DIR,
            "plan",
            "-var-file=terraform.tfvars",
            "-input=false",
            "-no-color",
            "-detailed-exitcode",
            f"-out={PLAN_FILE}",
            check=False,
        )
        assert (
            result.returncode == 2
        ), f"Expected a plan with changes (exit code 2), got {result.returncode}"

        plan_json = _plan_json()
        changes = _managed_changes(plan_json)
        LOG.info(
            "Upgrading from %s changes:\n%s",
            upgrade_from_version,
            "\n".join(_describe(change) for change in changes.values()),
        )

        plan = UpgradePlan(plan_json, upgrade_from_version)
        plan.assert_keeps(KEPT_TYPES)
        plan.assert_deletes_only(ALLOWED_DELETES)
        plan.assert_imports(CONTAINER_INSIGHTS_ADDRESS)
        _assert_archive_bucket_kept(changes, bucket_name, upgrade_from_version)
        if not _replicates(upgrade_from_version):
            _assert_replication_added(changes, replication_region)
        if _version_key(upgrade_from_version) >= _version_key(FIRST_AL2023_VERSION):
            newest = images.newest()
            HostImagePlan(changes).assert_kept(
                upgrade_from_version,
                published_image=newest if newest != newest_at_apply else None,
            )

        terraform(TERRAFORM_DIR, "apply", "-input=false", "-no-color", PLAN_FILE)

        registry.wait_until_answering()
        assert registry.download(TEST_MODULE, PUBLISHED_VERSION) == archive, (
            f"After upgrading from {upgrade_from_version}, {TEST_MODULE} "
            f"{PUBLISHED_VERSION} downloads other bytes than were published"
        )
        roles = HostRoles(
            boto3_session, aws_region, SERVICE_NAME
        ).assert_cant_touch_other_clusters()
        LOG.info(
            "Upgraded from %s: the registry serves %s %s; the hosts' roles %s can't touch other clusters",
            upgrade_from_version,
            TEST_MODULE,
            PUBLISHED_VERSION,
            roles,
        )


def _replicates(version: str) -> bool:
    """
    Tell whether a release replicates the archives, and so takes ``replication_region``.

    :param version: The release, for example ``0.5.0``.
    :return: True for :data:`FIRST_REPLICATING_VERSION` and later releases.
    """
    return _version_key(version) >= _version_key(FIRST_REPLICATING_VERSION)


def _version_key(version: str) -> Tuple[int, ...]:
    """
    Make a release comparable.

    :param version: The release, for example ``0.5.0``.
    :return: Its numbers, for example ``(0, 5, 0)``.
    """
    return tuple(int(part) for part in version.split("."))


def _registry_source(version: str) -> str:
    """
    Make the ``source`` and ``version`` lines of a released registry.

    :param version: The release, for example ``0.5.0``.
    :return: The two lines, for :func:`_write_module_tf`.
    """
    return (
        'source  = "registry.infrahouse.com/infrahouse/registry/aws"\n'
        f'  version = "{version}"'
    )


def _write_module_tf(
    source: str, with_replication: bool, with_alarm_emails: bool = False
) -> None:
    """
    Write the module block of the test root.

    :param source: The ``source`` (and ``version``) lines of the module block.
    :param with_replication: Pass ``replication_region``; releases before
        :data:`FIRST_REPLICATING_VERSION` have no such input.
    :param with_alarm_emails: Pass ``alarm_emails``; this checkout requires it
        and the releases in :data:`UPGRADE_FROM_VERSIONS` have no such input.
    """
    replication = (
        "  replication_region = var.replication_region\n" if with_replication else ""
    )
    alarm_emails = (
        '  alarm_emails = ["test@example.com"]\n' if with_alarm_emails else ""
    )
    with open(osp.join(TERRAFORM_DIR, MODULE_TF), "w", encoding="utf-8") as fp:
        fp.write(
            'module "registry" {\n'
            f"  {source}\n"
            "  providers = {\n"
            "    aws = aws\n"
            "  }\n"
            "  environment      = var.environment\n"
            "  subnets_backend  = var.backend_subnets\n"
            "  subnets_frontend = var.frontend_subnets\n"
            "  zone_id          = var.zone_id\n"
            "  access_log_force_destroy = true\n"
            f"{replication}"
            f"{alarm_emails}"
            "  cognito_users = [\n"
            "    {\n"
            '      email     = "aleks@infrahouse.com"\n'
            '      full_name = "Aleks"\n'
            "    }\n"
            "  ]\n"
            "}\n"
        )
    # make lint runs terraform fmt -check -recursive, which also reads this generated file.
    terraform(TERRAFORM_DIR, "fmt", MODULE_TF)


def _switch_to_local_source(
    upgrade_from_version: str, insights: "ContainerInsightsLogGroup"
) -> None:
    """
    Point the module block at this checkout, import the Container Insights log
    group, and re-initialize the root.

    If ``terraform init`` fails, put the released source back and drop the
    import, so that ``terraform destroy`` in ``terraform_apply`` can still run.

    :param upgrade_from_version: The release the root was applied with.
    :param insights: The log group to import.
    """
    _write_module_tf(LOCAL_SOURCE, with_replication=True, with_alarm_emails=True)
    insights.write_import(TERRAFORM_DIR, CONTAINER_INSIGHTS_ADDRESS)
    try:
        terraform(TERRAFORM_DIR, "init", "-no-color")
    except CalledProcessError:
        ContainerInsightsLogGroup.remove_import(TERRAFORM_DIR)
        _write_module_tf(
            _registry_source(upgrade_from_version),
            with_replication=_replicates(upgrade_from_version),
        )
        terraform(TERRAFORM_DIR, "init", "-no-color", check=False)
        raise


def _plan_json() -> Dict[str, Any]:
    """
    Read the saved plan as JSON.

    :return: Output of ``terraform show -json``.
    """
    return json.loads(
        run(
            ["terraform", "show", "-json", PLAN_FILE],
            cwd=TERRAFORM_DIR,
            stdout=PIPE,
            text=True,
            check=True,
        ).stdout
    )


def _managed_changes(plan: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """
    Index the plan's changes to managed resources by address, without no-ops.

    :param plan: Output of ``terraform show -json``.
    :return: Map of resource address to its ``resource_changes`` entry.
    """
    return {
        change["address"]: change
        for change in plan.get("resource_changes", [])
        if change["mode"] == "managed" and change["change"]["actions"] != ["no-op"]
    }


def _describe(change: Dict[str, Any]) -> str:
    """
    Describe one change: its address, actions, and what it changes.

    :param change: A ``resource_changes`` entry.
    :return: For example ``aws_s3_bucket.this: update (tags, tags_all)``.
    """
    actions = "+".join(change["change"]["actions"])
    if "update" in change["change"]["actions"]:
        details = f" ({', '.join(sorted(_changed_attributes(change['change'])))})"
    elif change["change"].get("replace_paths"):
        details = f" (forced by {change['change']['replace_paths']})"
    else:
        details = ""
    return f"{change['address']}: {actions}{details}"


def _changed_attributes(change: Dict[str, Any]) -> Set[str]:
    """
    Name the top-level attributes an update changes.

    :param change: The ``change`` of a ``resource_changes`` entry.
    :return: Attributes whose value differs before and after, or is unknown after.
    """
    before = change.get("before") or {}
    after = change.get("after") or {}
    unknown = change.get("after_unknown") or {}
    return {
        key
        for key in set(before) | set(after) | set(unknown)
        if before.get(key) != after.get(key) or _has_unknown(unknown.get(key))
    }


def _has_unknown(value: Any) -> bool:
    """
    Tell whether an ``after_unknown`` value marks anything unknown.

    :param value: An ``after_unknown`` value: a bool, or a list or dict of them.
    :return: True if any element is ``true``.
    """
    if isinstance(value, dict):
        return any(_has_unknown(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_unknown(item) for item in value)
    return value is True


def _deleted(changes: Dict[str, Dict[str, Any]], module_address: str) -> List[str]:
    """
    List what the plan deletes or replaces in a module.

    :param changes: Output of :func:`_managed_changes`.
    :param module_address: For example ``module.registry.module.terraform-registry-bucket``.
    :return: Addresses whose actions include ``delete``.
    """
    return sorted(
        address
        for address, change in changes.items()
        if change.get("module_address") == module_address
        and "delete" in change["change"]["actions"]
    )


def _assert_archive_bucket_kept(
    changes: Dict[str, Dict[str, Any]], bucket_name: str, upgrade_from_version: str
) -> None:
    """
    Fail if the plan deletes or replaces any S3 bucket of the bucket module.

    :param changes: Output of :func:`_managed_changes`.
    :param bucket_name: Name of the archive bucket that the release created.
    :param upgrade_from_version: The release the upgrade starts from.
    """
    deleted_buckets = [
        address
        for address in _deleted(changes, BUCKET_MODULE)
        if changes[address]["type"] == "aws_s3_bucket"
    ]
    assert not deleted_buckets, (
        f"Upgrading from {upgrade_from_version} deletes or replaces S3 buckets: "
        + ", ".join(_describe(changes[address]) for address in deleted_buckets)
    )
    archive = changes.get(ARCHIVE_BUCKET)
    if archive is not None:
        assert archive["change"]["after"]["bucket"] == bucket_name, (
            f"{ARCHIVE_BUCKET} changes its name from {bucket_name} to "
            f"{archive['change']['after']['bucket']}"
        )
        LOG.info("%s keeps its name %s", _describe(archive), bucket_name)


def _in_module(module_address: Optional[str], module: str) -> bool:
    """
    Tell whether a resource's module is ``module`` or a module in it.

    :param module_address: ``module_address`` of a ``resource_changes`` entry; None for the root module.
    :param module: For example ``module.registry.module.ecs``.
    :return: True for ``module`` itself and for ``module.registry.module.ecs.module.pod[0]``.
    """
    if module_address is None:
        return False
    return module_address == module or module_address.startswith(f"{module}.")


def _assert_replication_added(
    changes: Dict[str, Dict[str, Any]], replication_region: str
) -> None:
    """
    Fail unless the plan creates the replica in ``replication_region`` and replication to it.

    :param changes: Output of :func:`_managed_changes`.
    :param replication_region: The region the test root passes to the module.
    """
    created = {
        address
        for address, change in changes.items()
        if change["change"]["actions"] == ["create"]
    }
    missing = sorted(BUCKET_MODULE_EXPECTED_CREATES - created)
    assert not missing, f"The upgrade doesn't create {missing}"
    replica = changes[f"{BUCKET_MODULE}.aws_s3_bucket.replica[0]"]["change"]["after"]
    assert (
        replica["region"] == replication_region
    ), f"The replica bucket goes to {replica['region']}, not {replication_region}"


class HostImagePlan:
    """
    What an upgrade plan does to the hosts' image: the ``image_id`` of the launch
    templates in the ECS module.
    """

    def __init__(self, changes: Dict[str, Dict[str, Any]]):
        """
        :param changes: Output of :func:`_managed_changes`.
        """
        self._templates = {
            address: change["change"]
            for address, change in changes.items()
            if change["type"] == "aws_launch_template"
            and _in_module(change.get("module_address"), ECS_MODULE)
        }

    def assert_kept(
        self, upgrade_from_version: str, published_image: Optional[str]
    ) -> None:
        """
        Fail if the plan changes the hosts' image.

        :param upgrade_from_version: The release the upgrade starts from.
        :param published_image: An image AWS published while the test ran, if
            any. The lookup picks it, so the image may change to it.
        """
        changed = self.changed()
        unexpected = {
            address: images
            for address, images in changed.items()
            if published_image is None or images[1] != published_image
        }
        assert not unexpected, (
            f"Upgrading from {upgrade_from_version} changes the hosts' image:\n"
            + "\n".join(
                f"{address}: {before} -> {after or '(known after apply)'}"
                for address, (before, after) in unexpected.items()
            )
        )
        if changed:
            LOG.info(
                "Upgrading from %s moves the hosts to %s, which AWS published during the test",
                upgrade_from_version,
                published_image,
            )
        else:
            LOG.info("Upgrading from %s keeps the hosts' image", upgrade_from_version)

    def changed(self) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
        """
        Find the launch templates whose image changes.

        :return: Map of address to the image before and after the change. After
            is None if the plan doesn't know it until apply.
        """
        images = {
            address: (
                (change.get("before") or {}).get("image_id"),
                (change.get("after") or {}).get("image_id"),
            )
            for address, change in self._templates.items()
        }
        return {
            address: (before, after)
            for address, (before, after) in images.items()
            if before != after
        }


class UpgradePlan:
    """
    What an upgrade plan replaces, destroys and imports, anywhere in the root module.
    """

    def __init__(self, plan: Dict[str, Any], upgrade_from_version: str):
        """
        :param plan: Output of ``terraform show -json``.
        :param upgrade_from_version: The release the upgrade starts from.
        """
        self._changes = _managed_changes(plan)
        # An import that changes nothing is a no-op, which _managed_changes leaves out.
        self._imported = {
            change["address"]
            for change in plan.get("resource_changes", [])
            if change["change"].get("importing")
        }
        self._upgrade_from_version = upgrade_from_version

    # --- Public methods ---

    def assert_deletes_only(self, allowed: FrozenSet[str]) -> None:
        """
        Fail if the plan replaces or destroys anything that ``allowed`` doesn't name.

        :param allowed: Resource addresses the plan may replace or destroy.
        """
        unexpected = [address for address in self.deleted() if address not in allowed]
        assert not unexpected, (
            f"Upgrading from {self._upgrade_from_version} replaces or destroys:\n"
            + "\n".join(_describe(self._changes[address]) for address in unexpected)
        )

    def assert_imports(self, address: str) -> None:
        """
        Fail unless the plan imports a resource.

        :param address: The resource's address.
        """
        assert (
            address in self._imported
        ), f"Upgrading from {self._upgrade_from_version} doesn't import {address}; it imports {sorted(self._imported)}"

    def assert_keeps(self, types: FrozenSet[str]) -> None:
        """
        Fail if the plan replaces or destroys any resource of the given types.

        :param types: Resource types, for example ``aws_lb``.
        """
        lost = [
            address
            for address in self.deleted()
            if self._changes[address]["type"] in types
        ]
        assert not lost, (
            f"Upgrading from {self._upgrade_from_version} replaces or destroys what the registry must keep:\n"
            + "\n".join(_describe(self._changes[address]) for address in lost)
        )

    def deleted(self) -> List[str]:
        """
        List what the plan replaces or destroys.

        :return: Addresses whose actions include ``delete``, sorted.
        """
        return sorted(
            address
            for address, change in self._changes.items()
            if "delete" in change["change"]["actions"]
        )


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

    def write_import(self, terraform_dir: str, address: str) -> None:
        """
        Write an ``import`` block for the log group into a root module, as a
        caller does when upgrading.

        :param terraform_dir: Path to the root module.
        :param address: Address of the log group's resource.
        """
        with open(osp.join(terraform_dir, IMPORT_TF), "w", encoding="utf-8") as fp:
            fp.write(f'import {{\n  to = {address}\n  id = "{self.name}"\n}}\n')
        # make lint runs terraform fmt -check -recursive, which also reads this generated file.
        terraform(terraform_dir, "fmt", IMPORT_TF)

    # --- Public static methods ---

    @staticmethod
    def remove_import(terraform_dir: str) -> None:
        """
        Remove the ``import`` block that :meth:`write_import` wrote, if any.

        :param terraform_dir: Path to the root module.
        """
        file_path = osp.join(terraform_dir, IMPORT_TF)
        if osp.isfile(file_path):
            os.remove(file_path)
