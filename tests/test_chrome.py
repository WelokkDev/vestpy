"""python -m vestpy.chrome: the Vest Chrome window, started the macOS way or the Windows way."""

from __future__ import annotations

from pathlib import Path

import pytest

import vestpy.chrome as chrome_module
from vestpy.cdp import Target
from vestpy.chrome import (
    CREATE_NEW_PROCESS_GROUP,
    DETACHED_PROCESS,
    NQ_PAGE,
    WINDOWS_INSTALLS,
    chrome_command,
    chrome_flags,
    find_chrome_exe,
    main,
)


@pytest.fixture
def installs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every Windows install folder points under tmp_path, with no Chrome in any of them."""
    for var in WINDOWS_INSTALLS:
        monkeypatch.setenv(var, str(tmp_path / var))
    return tmp_path


def _install(base: Path) -> Path:
    exe = base / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.touch()
    return exe


def test_a_mac_opens_a_new_chrome_through_open() -> None:
    assert chrome_command(9222, "darwin") == ["open", "-na", "Google Chrome", "--args", *chrome_flags(9222)]


def test_windows_runs_chrome_exe_with_the_same_flags(installs: Path) -> None:
    exe = _install(installs / "PROGRAMFILES")
    assert chrome_command(9222, "win32") == [str(exe), *chrome_flags(9222)]


def test_chrome_installed_for_all_users_comes_first(installs: Path) -> None:
    _install(installs / "LOCALAPPDATA")
    system = _install(installs / "PROGRAMFILES")
    assert find_chrome_exe() == system


def test_chrome_installed_for_one_user_is_found(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PROGRAMFILES(X86)")
    user = _install(installs / "LOCALAPPDATA")
    assert find_chrome_exe() == user


def test_without_chrome_it_says_where_it_looked(installs: Path) -> None:
    with pytest.raises(FileNotFoundError, match="LOCALAPPDATA"):
        find_chrome_exe()


NEW_TAB = Target("new", "chrome://newtab/", "New Tab", "ws://new")
NQ_TAB = Target("nq", f"{NQ_PAGE}?tab=trades", "NQ", "ws://nq")
BTC_PAGE = "https://next.vestmarkets.com/trade/BTC-PERP"
BTC_TAB = Target("btc", BTC_PAGE, "BTC", "ws://btc")


class _Chrome:
    """Chrome as its debugging port shows it: each look at its tabs gets the next listing, None
    for a closed port, and the last listing stays. It records what is started and opened."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *listings: list[Target] | None) -> None:
        self._listings = list(listings)
        self.started: list[tuple[list[str], dict[str, object]]] = []
        self.waited_on: list[list[str]] = []
        self.opened: list[str] = []
        monkeypatch.setattr(chrome_module, "POLL_S", 0)
        monkeypatch.setattr(chrome_module, "list_targets", self._list)
        monkeypatch.setattr(chrome_module, "open_tab", self._open)
        monkeypatch.setattr(chrome_module.subprocess, "Popen", self._popen)
        monkeypatch.setattr(chrome_module.subprocess, "run", self._run)

    def _list(self, _port: int) -> list[Target]:
        listing = self._listings.pop(0) if len(self._listings) > 1 else self._listings[0]
        if listing is None:
            raise ConnectionRefusedError
        return listing

    def _open(self, url: str, _port: int) -> None:
        self.opened.append(url)

    def _popen(self, cmd: list[str], **kwargs: object) -> None:
        self.started.append((cmd, kwargs))

    def _run(self, cmd: list[str], **_kwargs: object) -> None:
        self.waited_on.append(cmd)


def test_windows_starts_chrome_without_waiting_for_it_then_opens_the_nq_page(
    installs: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _install(installs / "PROGRAMFILES")
    chrome = _Chrome(monkeypatch, None, None, [NEW_TAB])
    assert main([], platform="win32") == 0
    assert chrome.waited_on == []
    [(cmd, kwargs)] = chrome.started
    assert cmd == [str(exe), *chrome_flags(9222)]
    assert kwargs["creationflags"] == DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    assert chrome.opened == [NQ_PAGE]


def test_a_restored_nq_tab_is_not_opened_again(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(installs / "PROGRAMFILES")
    chrome = _Chrome(monkeypatch, None, None, [], [NQ_TAB])
    assert main([], platform="win32") == 0
    assert chrome.opened == []


def test_a_chrome_already_running_gets_its_nq_tab_back(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _Chrome(monkeypatch, [BTC_TAB])
    assert main([], platform="win32") == 0
    assert chrome.started == [] and chrome.opened == [NQ_PAGE]


def test_a_chrome_already_on_the_nq_page_is_left_alone(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _Chrome(monkeypatch, [NEW_TAB, NQ_TAB])
    assert main([], platform="win32") == 0
    assert chrome.started == [] and chrome.opened == []


def test_a_url_given_replaces_the_nq_page(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _Chrome(monkeypatch, [NQ_TAB])
    assert main(["--url", BTC_PAGE], platform="win32") == 0
    assert chrome.opened == [BTC_PAGE]


def test_a_mac_opens_an_empty_window(monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _Chrome(monkeypatch, None, [NEW_TAB])
    assert main([], platform="darwin") == 0
    assert chrome.waited_on == [chrome_command(9222, "darwin")]
    assert chrome.started == [] and chrome.opened == []


def test_without_chrome_windows_starts_nothing(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chrome = _Chrome(monkeypatch, None)
    assert main([], platform="win32") == 1
    assert chrome.started == [] and chrome.opened == []


def test_a_port_that_never_opens_opens_no_page(installs: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(installs / "PROGRAMFILES")
    chrome = _Chrome(monkeypatch, None)
    assert main([], platform="win32") == 1
    assert len(chrome.started) == 1 and chrome.opened == []


def test_the_dock_app_is_macs_only() -> None:
    assert main(["--install-app"], platform="win32") == 1
