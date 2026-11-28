import logging

import pytest
from infrahouse_core.logging import setup_logging

LOG = logging.getLogger(__name__)

setup_logging(LOG, debug=True)


def pytest_configure(config: pytest.Config) -> None:
    """
    Register the markers the tests use.

    :param config: The pytest configuration.
    """
    config.addinivalue_line(
        "markers",
        "upgrade: upgrades a registry deployed from the latest release (select with -m upgrade)",
    )
