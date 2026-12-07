"""A trader's hold on its tab, which keeps other vestpy processes from refreshing it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from vestpy.trade import Refused
from vestpy.trade.tab_hold import TabHold, trader_on

HOLD_UNTIL_TOLD = """
import sys
from pathlib import Path
from vestpy.trade.tab_hold import TabHold

with TabHold(9222, "NAS100-PERP", Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


def test_a_tab_is_held_only_while_its_trader_is_connected(tmp_path: Path) -> None:
    assert trader_on(9222, "NAS100-PERP", tmp_path) is None
    with TabHold(9222, "NAS100-PERP", tmp_path):
        assert trader_on(9222, "NAS100-PERP", tmp_path) == f"pid {os.getpid()}"
        assert trader_on(9222, "BTC-PERP", tmp_path) is None  # another tab
        assert trader_on(9333, "NAS100-PERP", tmp_path) is None  # another Chrome
    assert trader_on(9222, "NAS100-PERP", tmp_path) is None


def test_a_second_trader_is_refused_and_leaves_the_first_one_s_hold(tmp_path: Path) -> None:
    with TabHold(9222, "NAS100-PERP", tmp_path):
        with pytest.raises(Refused, match=rf"another trader \(pid {os.getpid()}\) is connected to this tab"):
            with TabHold(9222, "NAS100-PERP", tmp_path):
                pass
        assert trader_on(9222, "NAS100-PERP", tmp_path) is not None
    with TabHold(9222, "NAS100-PERP", tmp_path):
        pass


def test_another_process_s_hold_is_seen_and_ends_when_that_process_is_killed(tmp_path: Path) -> None:
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD_UNTIL_TOLD, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "held"
        assert trader_on(9222, "NAS100-PERP", tmp_path) == f"pid {holder.pid}"
        with pytest.raises(Refused, match=rf"another trader \(pid {holder.pid}\)"), TabHold(9222, "NAS100-PERP", tmp_path):
            pass
        holder.kill()  # it gets no chance to let go
        holder.wait(10)
        assert trader_on(9222, "NAS100-PERP", tmp_path) is None
        with TabHold(9222, "NAS100-PERP", tmp_path):
            pass
    finally:
        holder.kill()
        holder.wait(10)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports a file in the folder's place as a missing path")
def test_a_data_folder_that_cant_be_used_is_refused_rather_than_taken_as_free(tmp_path: Path) -> None:
    (tmp_path / "trade").write_text("")  # a file where the holds' folder goes
    with pytest.raises(Refused, match="can't tell whether a trader is connected"):
        trader_on(9222, "NAS100-PERP", tmp_path)
    with pytest.raises(Refused, match="can't hold the tab"), TabHold(9222, "NAS100-PERP", tmp_path):
        pass
