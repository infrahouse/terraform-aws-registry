"""
The ``ami_id`` input takes an image ID or null, and nothing else.

A value that isn't an image ID must fail before Terraform creates anything,
with a message that says what's wrong. ``test_module`` shows that an image
passed in ``ami_id`` is the one the hosts launch from.
"""

import json
from os import path as osp
from textwrap import dedent
from typing import Any, Dict, List, Optional

import pytest

from tests.helpers import ENVIRONMENT, prepare_registry_root, terraform

# Real image IDs have 8 or 17 lowercase hex digits after "ami-". These are
# placeholders: validate checks the format and looks nothing up.
ACCEPTED = [None, "ami-12345678", "ami-0123456789abcdef0"]
REJECTED = [
    "",
    "not-an-image",
    "ami-",
    "ami-1234567",
    "ami-123456789",
    "ami-0123456789abcdef",
    "ami-0123456789abcdef01",
    "ami-0123456789ABCDEF0",
    "ami-0123456789abcdefg",
    "i-0123456789abcdef0",
    " ami-12345678",
]

# The summary Terraform gives a failed validation rule.
INVALID_VALUE = "Invalid value for variable"

# What every rejection of ami_id says, before the value it got.
MESSAGE = "ami_id must be an EC2 image ID"


class FormatRoot:
    """
    A root module that passes a literal ``ami_id`` to this checkout of the module.

    ``terraform validate`` checks the validation rules of a module's inputs when their values are literals,
    so it needs no AWS credentials. The other inputs are placeholders.
    """

    MODULE_TF = "registry.tf"

    def __init__(self, path: str):
        """
        :param path: Directory for the root module.
        """
        self._path = path

    def init(self) -> None:
        """
        Write the module block and download the modules and providers it needs.
        """
        self.write(None)
        terraform(self._path, "init", "-backend=false", "-input=false", "-no-color")

    def validate(self, ami_id: Optional[str]) -> List[Dict[str, Any]]:
        """
        Pass ``ami_id`` to the module and validate the root module.

        :param ami_id: Value for ``ami_id``; None passes null.
        :return: The errors ``terraform validate`` reports.
        """
        self.write(ami_id)
        result = terraform(self._path, "validate", "-json", "-no-color", check=False)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        return [
            diagnostic
            for diagnostic in diagnostics
            if diagnostic["severity"] == "error"
        ]

    def write(self, ami_id: Optional[str]) -> None:
        """
        Write the module block with ``ami_id`` as a literal.

        :param ami_id: Value for ``ami_id``; None passes null.
        """
        source = osp.relpath(
            osp.dirname(osp.dirname(osp.abspath(__file__))), self._path
        )
        with open(osp.join(self._path, self.MODULE_TF), "w", encoding="utf-8") as fp:
            # An HCL value accepts JSON syntax, so json.dumps() writes the literal.
            # validate doesn't configure the provider, so it makes no AWS calls.
            fp.write(dedent(f"""\
                    provider "aws" {{
                      region = "us-west-2"
                    }}

                    module "registry" {{
                      source = {json.dumps(source)}
                      providers = {{
                        aws = aws
                      }}
                      environment        = {json.dumps(ENVIRONMENT)}
                      subnets_backend    = ["subnet-00000000000000001", "subnet-00000000000000002"]
                      subnets_frontend   = ["subnet-00000000000000003", "subnet-00000000000000004"]
                      zone_id            = "Z00000000000000000000"
                      replication_region = "us-east-1"
                      cognito_users      = []
                      alarm_emails       = ["test@example.com"]
                      ami_id             = {json.dumps(ami_id)}
                    }}
                    """))


@pytest.fixture(scope="module")
def format_root(tmp_path_factory: pytest.TempPathFactory) -> FormatRoot:
    """
    A root module, initialized once for all the format tests.

    :param tmp_path_factory: pytest's factory of temporary directories.
    :return: The root module.
    """
    root = FormatRoot(str(tmp_path_factory.mktemp("ami-id-format")))
    root.init()
    return root


@pytest.mark.parametrize("ami_id", ACCEPTED, ids=[json.dumps(v) for v in ACCEPTED])
def test_ami_id_accepts(format_root: FormatRoot, ami_id: Optional[str]) -> None:
    """
    An image ID with 8 or 17 hex digits passes validation, and so does null.
    """
    errors = format_root.validate(ami_id)
    assert not errors, f"ami_id = {json.dumps(ami_id)} fails validation: {errors}"


@pytest.mark.parametrize("ami_id", REJECTED, ids=[json.dumps(v) for v in REJECTED])
def test_ami_id_rejects(format_root: FormatRoot, ami_id: str) -> None:
    """
    Anything else fails validation with a message that names the input and repeats the value.
    """
    errors = format_root.validate(ami_id)
    assert [error["summary"] for error in errors] == [
        INVALID_VALUE
    ], f"ami_id = {json.dumps(ami_id)}: expected one {INVALID_VALUE!r} error, got {errors}"
    detail = errors[0]["detail"]
    assert MESSAGE in detail, f"Unexpected message: {detail}"
    assert (
        f"Got: {json.dumps(ami_id)}" in detail
    ), f"The message doesn't repeat the value: {detail}"


@pytest.mark.parametrize("aws_provider_version", ["~> 6.0"], ids=["aws-6"])
def test_ami_id_rejected_at_plan(
    service_network: Dict,
    subzone: Dict,
    aws_region: str,
    test_role_arn: str,
    aws_provider_version: str,
) -> None:
    """
    A value that only becomes known at plan, as one read from an SSM parameter does, fails the plan.

    The test root passes its ``ami_id`` variable to the module, so ``terraform validate`` can't see the value.
    """
    not_an_image = "not-an-image"
    terraform_dir = osp.join("test_data", "registry")
    prepare_registry_root(
        terraform_dir,
        aws_provider_version,
        aws_region,
        service_network,
        subzone,
        test_role_arn,
        extra_tfvars={"ami_id": not_an_image},
    )
    terraform(terraform_dir, "init", "-input=false", "-no-color")
    result = terraform(
        terraform_dir,
        "plan",
        "-var-file=terraform.tfvars",
        "-input=false",
        "-no-color",
        "-json",
        check=False,
    )
    assert result.returncode == 1, f"Expected the plan to fail, got {result.returncode}"
    # With -json, each line terraform writes to stdout is a JSON message; stderr is merged in.
    messages = [
        json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")
    ]
    errors = [
        message["diagnostic"]
        for message in messages
        if message.get("type") == "diagnostic"
        and message["diagnostic"]["severity"] == "error"
    ]
    assert [error["summary"] for error in errors] == [
        INVALID_VALUE
    ], f"Expected one {INVALID_VALUE!r} error, got {errors}"
    assert f'Got: "{not_an_image}"' in errors[0]["detail"], errors[0]["detail"]
