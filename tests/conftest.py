"""Run every pytest test with outbound network blocked (see offline.py)."""

from collections.abc import Iterator

import pytest
from offline import network_blocked


@pytest.fixture(autouse=True)
def block_outbound_network() -> Iterator[None]:
    with network_blocked():
        yield
