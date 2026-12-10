"""
A client for the registry that the module runs: Tapir, as Terraform and a module's release workflow use it.
"""

import io
import secrets
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Dict, List

import requests
from botocore.client import BaseClient

from tests.conftest import LOG

# Tapir keeps deploy keys in this table, under the ID <namespace>-<name>-<provider>.
DEPLOY_KEYS_TABLE = "DeployKeys"

ANSWER_TIMEOUT = 1200
ANSWER_POLL_INTERVAL = 15
REQUEST_TIMEOUT = 60


class Tapir:
    """
    The registry at a URL: its discovery document, and the module endpoints Terraform and ``ih-registry upload``
    use.

    A module is named ``<namespace>/<name>/<provider>``, for example ``infrahouse/registry-test/aws``.
    """

    def __init__(self, url: str, dynamodb_client: BaseClient):
        """
        :param url: The registry's URL, for example ``https://registry.example.com``.
        :param dynamodb_client: Boto3 DynamoDB client in the region the registry runs in.
        """
        self._url = url.rstrip("/")
        self._dynamodb_client = dynamodb_client

    # --- Public methods ---

    def download(self, module: str, version: str) -> bytes:
        """
        Download a module version as Terraform does: ask the registry where it is, then fetch it from there.

        :param module: ``<namespace>/<name>/<provider>``.
        :param version: The version, for example ``0.1.0``.
        :return: The archive.
        :raise requests.HTTPError: If the registry or the archive's location answers with an error.
        :raise LookupError: If the registry doesn't say where the archive is.
        """
        response = requests.get(
            f"{self._modules_url}/{module}/{version}/download", timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        location = response.headers.get("X-Terraform-Get")
        if not location:
            raise LookupError(
                f"{module} {version}: the registry answered {response.status_code} without X-Terraform-Get"
            )
        archive = requests.get(location, timeout=REQUEST_TIMEOUT)
        archive.raise_for_status()
        return archive.content

    def publish(self, module: str, version: str, archive: bytes) -> None:
        """
        Publish a module version as ``ih-registry upload`` does, with a deploy key this method writes to the
        ``DeployKeys`` table first, as an admin does in the Tapir UI.

        :param module: ``<namespace>/<name>/<provider>``.
        :param version: The version, for example ``0.1.0``.
        :param archive: A zip of the module.
        :raise requests.HTTPError: If the registry refuses the upload.
        """
        deploy_key = self._create_deploy_key(module)
        response = requests.post(
            f"{self._modules_url}/{module}/{version}",
            headers={"x-api-key": deploy_key},
            files={"archive": archive},
            timeout=REQUEST_TIMEOUT,
        )
        LOG.info(
            "Publishing %s %s: %d %s",
            module,
            version,
            response.status_code,
            response.text,
        )
        response.raise_for_status()

    def versions(self, module: str) -> List[str]:
        """
        List the versions of a module, as ``terraform init`` does.

        :param module: ``<namespace>/<name>/<provider>``.
        :return: The versions the registry has.
        :raise requests.HTTPError: If the registry answers with an error.
        """
        response = requests.get(
            f"{self._modules_url}/{module}/versions", timeout=REQUEST_TIMEOUT
        )
        response.raise_for_status()
        return [
            version["version"]
            for entry in response.json()["modules"]
            for version in entry["versions"]
        ]

    def wait_until_answering(
        self, timeout: int = ANSWER_TIMEOUT, poll_interval: int = ANSWER_POLL_INTERVAL
    ) -> Dict[str, Any]:
        """
        Wait until the registry serves its discovery document, the first thing ``terraform init`` reads.

        Right after an apply, the DNS record may not resolve yet and the load balancer may have no healthy
        target, so connection errors and error statuses mean "not yet".

        :param timeout: How long to wait, in seconds.
        :param poll_interval: Seconds between attempts.
        :return: The discovery document.
        :raise TimeoutError: If the registry doesn't answer in time.
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                response = requests.get(
                    f"{self._url}/.well-known/terraform.json", timeout=REQUEST_TIMEOUT
                )
                if response.status_code == 200 and "modules.v1" in response.json():
                    LOG.info("%s answers: %s", self._url, response.text)
                    return response.json()
                reason = f"{response.status_code} {response.text[:200]}"
            except (requests.ConnectionError, requests.Timeout, ValueError) as err:
                reason = str(err)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"{self._url} didn't serve its discovery document in {timeout} seconds: {reason}"
                )
            LOG.info("Waiting for %s to answer: %s", self._url, reason)
            time.sleep(poll_interval)

    # --- Public static methods ---

    @staticmethod
    def module_archive(text: str) -> bytes:
        """
        Make a zip of a one-file module whose only output is ``text``, so its archive is told apart from any
        other.

        :param text: The output's value.
        :return: The zip.
        """
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("main.tf", f'output "text" {{\n  value = "{text}"\n}}\n')
        return buffer.getvalue()

    # --- Private properties ---

    @property
    def _modules_url(self) -> str:
        return f"{self._url}/terraform/modules/v1"

    # --- Private methods ---

    def _create_deploy_key(self, module: str) -> str:
        """
        Write a new deploy key for a module to the ``DeployKeys`` table, as the Tapir UI does.

        :param module: ``<namespace>/<name>/<provider>``.
        :return: The key.
        """
        key = secrets.token_urlsafe(32)
        self._dynamodb_client.put_item(
            TableName=DEPLOY_KEYS_TABLE,
            Item={
                "id": {"S": "-".join(module.split("/"))},
                "key": {"S": key},
                # Tapir reads it as a Java Instant: ISO-8601 in UTC, with a Z.
                "createdAt": {
                    "S": datetime.now(timezone.utc)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                },
            },
        )
        return key
