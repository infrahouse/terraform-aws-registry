"""
Upgrade an existing registry from a released version to this checkout.

The archive bucket holds the only copy of every published module version, so
the upgrade must never delete or replace it. The test deploys the released
module, points the root module at this checkout, and reads the plan.
"""

import json
from os import path as osp
from subprocess import PIPE, CalledProcessError, run
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

import pytest
from pytest_infrahouse import terraform_apply

from tests.conftest import LOG
from tests.helpers import (
    SERVICE_NAME,
    EcsImages,
    prepare_registry_root,
    replica_region_for,
    terraform,
)

# Releases to upgrade from. aws-control-493370826424 moves from 0.5.0 to 2.0.0,
# the latest release. 0.5.0 and 1.0.0 have no replication, so upgrading from
# them turns it on.
UPGRADE_FROM_VERSIONS = ["0.5.0", "1.0.0", "2.0.0"]

# The first release that replicates the archives and takes replication_region.
FIRST_REPLICATING_VERSION = "2.0.0"

# The first release that runs the hosts on Amazon Linux 2023. It and later releases
# look up the hosts' image as this checkout does with ami_id unset, so upgrading
# from them must keep the image.
FIRST_AL2023_VERSION = "1.0.0"
LOCAL_SOURCE = 'source = "./../../"'

TERRAFORM_DIR = osp.join("test_data", "registry-upgrade")
MODULE_TF = "registry.tf"
PLAN_FILE = "tfplan"

BUCKET_MODULE = "module.registry.module.terraform-registry-bucket"
ARCHIVE_BUCKET = f"{BUCKET_MODULE}.aws_s3_bucket.this"

# The ECS module and the modules in it. Its log groups hold up to a year of Tapir and host logs,
# and a log group with a new name replaces the old one, deleting its logs.
ECS_MODULE = "module.registry.module.ecs"

# What the bucket module may delete or replace in the upgrade: what s3-bucket's
# own upgrade notes say it does. They say nothing is replaced ("Upgrading from
# 0.9.0 or earlier ... Nothing is replaced", docs/configuration.md of
# terraform-aws-s3-bucket 0.10.0), so nothing may be.
BUCKET_MODULE_ALLOWED_DELETES: FrozenSet[str] = frozenset()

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
def test_upgrade_keeps_archive_bucket(
    service_network: Dict,
    subzone: Dict,
    aws_region: str,
    keep_after: bool,
    test_role_arn: str,
    cleanup_ecs_task_definitions,
    ec2_client,
    aws_provider_version: str,
    upgrade_from_version: str,
) -> None:
    """
    Apply a released version, switch to this checkout and plan the upgrade.

    No ``aws_s3_bucket`` in the bucket module may be deleted or replaced, and
    the bucket module may delete nothing that s3-bucket's upgrade notes don't
    list. Nothing in the ECS module may be deleted or replaced either: the test
    roots' environment isn't the ECS module's default, so log groups named
    after the environment would be replaced. From 1.0.0 on, the hosts' image
    must not change: the test root leaves ``ami_id`` unset. The plan isn't
    applied. Every change it has is logged.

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
        generated=(MODULE_TF, PLAN_FILE),
        extra_tfvars={"replication_region": replication_region},
    )
    _write_module_tf(
        _registry_source(upgrade_from_version),
        with_replication=_replicates(upgrade_from_version),
    )
    images = EcsImages(ec2_client)
    newest_at_apply = images.newest()

    with terraform_apply(
        TERRAFORM_DIR,
        destroy_after=not keep_after,
        json_output=True,
    ) as tf_output:
        cleanup_ecs_task_definitions(SERVICE_NAME)
        bucket_name = tf_output["bucket_name"]["value"]
        LOG.info("%s created archive bucket %s", upgrade_from_version, bucket_name)

        _switch_to_local_source(upgrade_from_version)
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

        changes = _managed_changes(_plan_json())
        LOG.info(
            "Upgrading from %s changes:\n%s",
            upgrade_from_version,
            "\n".join(_describe(change) for change in changes.values()),
        )

        _assert_archive_bucket_kept(changes, bucket_name, upgrade_from_version)
        _assert_bucket_module_deletes_nothing(changes, upgrade_from_version)
        _assert_ecs_module_deletes_nothing(changes, upgrade_from_version)
        if not _replicates(upgrade_from_version):
            _assert_replication_added(changes, replication_region)
        if _version_key(upgrade_from_version) >= _version_key(FIRST_AL2023_VERSION):
            newest = images.newest()
            HostImagePlan(changes).assert_kept(
                upgrade_from_version,
                published_image=newest if newest != newest_at_apply else None,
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


def _write_module_tf(source: str, with_replication: bool) -> None:
    """
    Write the module block of the test root.

    :param source: The ``source`` (and ``version``) lines of the module block.
    :param with_replication: Pass ``replication_region``; releases before
        :data:`FIRST_REPLICATING_VERSION` have no such input.
    """
    replication = (
        "  replication_region = var.replication_region\n" if with_replication else ""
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


def _switch_to_local_source(upgrade_from_version: str) -> None:
    """
    Point the module block at this checkout and re-initialize the root.

    If ``terraform init`` fails, put the released source back, so that
    ``terraform destroy`` in ``terraform_apply`` can still run.

    :param upgrade_from_version: The release the root was applied with.
    """
    _write_module_tf(LOCAL_SOURCE, with_replication=True)
    try:
        terraform(TERRAFORM_DIR, "init", "-no-color")
    except CalledProcessError:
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


def _assert_bucket_module_deletes_nothing(
    changes: Dict[str, Dict[str, Any]], upgrade_from_version: str
) -> None:
    """
    Fail if the bucket module deletes or replaces anything its upgrade notes don't list.

    :param changes: Output of :func:`_managed_changes`.
    :param upgrade_from_version: The release the upgrade starts from.
    """
    unexpected = [
        address
        for address in _deleted(changes, BUCKET_MODULE)
        if address not in BUCKET_MODULE_ALLOWED_DELETES
    ]
    assert not unexpected, (
        f"Upgrading from {upgrade_from_version}, the bucket module deletes or replaces "
        "what s3-bucket's upgrade notes don't list:\n"
        + "\n".join(_describe(changes[address]) for address in unexpected)
    )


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


def _assert_ecs_module_deletes_nothing(
    changes: Dict[str, Dict[str, Any]], upgrade_from_version: str
) -> None:
    """
    Fail if the plan deletes or replaces anything in the ECS module or the modules in it.

    :param changes: Output of :func:`_managed_changes`.
    :param upgrade_from_version: The release the upgrade starts from.
    """
    deleted = sorted(
        address
        for address, change in changes.items()
        if _in_module(change.get("module_address"), ECS_MODULE)
        and "delete" in change["change"]["actions"]
    )
    assert not deleted, (
        f"Upgrading from {upgrade_from_version}, the ECS module deletes or replaces:\n"
        + "\n".join(_describe(changes[address]) for address in deleted)
    )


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
