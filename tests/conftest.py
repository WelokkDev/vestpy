"""Gives every test its own data folder, where a trader's hold on its tab is kept, and stops
the page thread of every Rig a test made, after the test."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from rig import RIGS


@pytest.fixture(autouse=True)
def own_data_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VESTPY_DATA_PATH", str(tmp_path / "vestpy-data"))


@pytest.fixture(autouse=True)
def tabs_stay_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A test's feed never asks a real Chrome whether its tab is still there."""

    def listed(_target: object) -> bool:
        return True

    monkeypatch.setattr("vestpy.trade.feed.still_listed", listed)


@pytest.fixture(autouse=True)
def stop_page_threads() -> Iterator[None]:
    yield
    while RIGS:
        RIGS.pop().page.stop()
