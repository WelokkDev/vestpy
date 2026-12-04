"""Stops the page thread of every Rig a test made, after the test."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from rig import RIGS


@pytest.fixture(autouse=True)
def stop_page_threads() -> Iterator[None]:
    yield
    while RIGS:
        RIGS.pop().page.stop()
