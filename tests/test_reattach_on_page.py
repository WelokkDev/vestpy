"""The real `connect()` in a throwaway headless Chrome, on a small fake Vest: the order form's
replica, its sockets and its reloads. The tab is closed, and Chrome restarted, under the trader.

Slow, so it only runs when asked for: uv run pytest -m browser
"""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from rig import MARKET_LIST, D, book_msg
from test_reconnect import FLAT, NO_ORDERS, held

from vestpy.cdp import connect_session, list_targets, open_tab
from vestpy.chrome import find_chrome_exe
from vestpy.trade import Limits, connect
from vestpy.trade.events import Event, Resynced, StillArmed

pytest.importorskip("playwright.sync_api")
pytestmark = pytest.mark.browser

LIMITS = Limits(account="Account 02 Instant", max_size=D("0.001"), max_loss=D("1"), max_leverage=10)
PATH = "/trade/NAS100-PERP"
# The page reloads the account every minute; here every half second, to see a difference twice soon.
SCRIPT = """<script>boot({})
  document.querySelector("[data-testid=account-selector-trigger]").textContent = "ACCOUNT"
  const api = `http://api.vestmarkets.com:${location.port}`
  const sockets = ["/ws", "/ws/private"].map(path => new WebSocket(`ws://${location.host}${path}`))
  const load = () => ["/v3/positions/opened", "/v3/positions/opened-orders"].forEach(path => fetch(api + path))
  fetch(api + "/v3/exchangeInfo")
  load(); setInterval(load, 500)
</script>"""

# The replica's script takes the account as a string: this one also blanks the figures, as a logged-out page does.
LOGGED_OUT = '-"; document.querySelector("[data-testid=trading-power]").textContent = "'


class FakeVest:
    def __init__(self) -> None:
        self.positions: object = FLAT
        self.accounts = ["02 Account 02 Instant"]  # what each load of the page shows; the last one stays
        self.book: tuple[str, str] = ("27333.5", "27333.75")  # around the replica's own mid
        vest = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path.startswith("/ws"):
                    vest.serve_socket(self)
                    return
                account = vest.accounts[0]
                if self.path == PATH and len(vest.accounts) > 1:
                    vest.accounts.pop(0)
                bodies = {
                    PATH: (Path(__file__).parent / "order_form.html").read_text() + SCRIPT.replace("ACCOUNT", account),
                    "/v3/exchangeInfo": MARKET_LIST,
                    "/v3/positions/opened": json.dumps(vest.positions),
                    "/v3/positions/opened-orders": json.dumps(NO_ORDERS),
                }
                body = bodies.get(self.path)
                self.send_response(404 if body is None else 200)
                self.send_header("Content-Type", "text/html" if self.path == PATH else "application/json")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write((body or "").encode())

            def log_message(self, format: str, *args: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def serve_socket(self, request: BaseHTTPRequestHandler) -> None:
        key = request.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        request.wfile.write(
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode()
        )
        request.close_connection = True
        try:
            while True:  # until the page goes
                payload = b"{}" if request.path.endswith("private") else json.dumps(book_msg(*self.book)).encode()
                size = bytes([len(payload)]) if len(payload) < 126 else b"\x7e" + len(payload).to_bytes(2, "big")
                request.wfile.write(b"\x81" + size + payload)
                time.sleep(0.1)
        except OSError:
            pass


def _exe() -> str:
    if sys.platform == "darwin":
        exe = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        return exe if Path(exe).exists() else pytest.skip("no Chrome to test with")
    if sys.platform == "win32":
        return str(find_chrome_exe())
    return shutil.which("google-chrome") or pytest.skip("no Chrome to test with")


class Chrome:
    def __init__(self, profile: Path) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port: int = s.getsockname()[1]
        self._profile = profile
        self.start()

    def start(self) -> None:
        self._process = subprocess.Popen(
            [_exe(), "--headless=new", f"--user-data-dir={self._profile}", f"--remote-debugging-port={self.port}",
             "--no-first-run", "--host-resolver-rules=MAP api.vestmarkets.com 127.0.0.1", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        wait(lambda: self._up(), "Chrome to start")

    def _up(self) -> bool:
        try:
            return bool(list_targets(self.port))
        except OSError:
            return False

    def quit(self) -> None:
        self._process.terminate()
        self._process.wait(10)

    def open_loaded(self, url: str) -> None:
        """Open a tab and let it load: `connect` refreshes it at once, and a refresh before that is lost."""
        open_tab(url, self.port)
        wait(lambda: any(t.url == url and t.title == "replica" for t in list_targets(self.port)), "the tab to load")

    def close_tab(self, url: str) -> None:
        [tab] = [t for t in list_targets(self.port) if t.url == url]
        urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/close/{tab.id}", timeout=5).close()


def wait(done: Callable[[], bool], what: str, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, f"waited {seconds:g} s for {what}"
        time.sleep(0.05)


@pytest.fixture
def vest(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeVest]:
    vest = FakeVest()
    for module in ("vestpy.cdp", "vestpy.trade.page", "vestpy.trade.tab_finder"):
        monkeypatch.setattr(importlib.import_module(module), "ORIGIN", vest.origin)
    yield vest
    vest.server.shutdown()


@pytest.fixture
def chrome(tmp_path: Path) -> Iterator[Chrome]:
    chrome = Chrome(tmp_path / "profile")
    yield chrome
    chrome.quit()


def test_an_armed_stop_and_a_position_survive_the_tab_closing_and_reopening(vest: FakeVest, chrome: Chrome) -> None:
    url = vest.origin + PATH
    chrome.open_loaded(url)
    events: list[Event] = []

    def resynced() -> list[Resynced]:
        return [e for e in events if isinstance(e, Resynced)]

    with connect(LIMITS, port=chrome.port, on_event=events.append) as trader:
        ticket = trader.stop("buy", D("0.0001"), D("27340"), sl=D("27300"), tp=D("27400"))
        chrome.close_tab(url)
        wait(lambda: trader.health().codes == ("tab_lost",), "the loss to show")
        open_tab(url, chrome.port)
        wait(lambda: any(isinstance(e, StillArmed) for e in events), "the stop to be armed on the new tab")
        assert len(resynced()) == 1 and trader.health().state == "ready"
        vest.book = ("27339.75", "27340")
        fired = trader.wait_filled(ticket, 10)  # a dry run: its ticket comes back once it would be sent
        assert fired is not None and fired.number == ticket.number

        # Lost again, and a position is open by the time the tab is back.
        chrome.close_tab(url)
        wait(lambda: trader.health().codes == ("tab_lost",), "the second loss to show")
        vest.positions = held()
        open_tab(url, chrome.port)
        wait(lambda: len(resynced()) == 2, "the second check")
        assert [p.position_id for p in resynced()[1].found] == ["p1"]


def test_the_tab_is_opened_again_after_chrome_restarts(
    vest: FakeVest, chrome: Chrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vestpy.trade.tab_finder.OPEN_AFTER_S", 1.0)
    chrome.open_loaded(vest.origin + PATH)
    events: list[Event] = []
    with connect(LIMITS, port=chrome.port, on_event=events.append) as trader:
        chrome.quit()
        wait(lambda: "is Vest Chrome open?" in trader.health().why, "Chrome to be missed")
        chrome.start()
        wait(lambda: any(isinstance(e, Resynced) for e in events), "the trader to be back")
        wait(lambda: trader.health().state == "ready", "a fresh price")
        trader.market("buy", D("0.0001"), sl=D("27300"), tp=D("27400"))  # a dry run, filled in on the new page
        assert any("dry run, not sent" in str(e) for e in events)


def test_a_refresh_that_changes_the_account_is_waited_out_until_it_is_switched_back(vest: FakeVest, chrome: Chrome) -> None:
    url = vest.origin + PATH
    chrome.open_loaded(url)
    events: list[Event] = []
    with connect(LIMITS, port=chrome.port, on_event=events.append) as trader:
        chrome.close_tab(url)
        wait(lambda: trader.health().codes == ("tab_lost",), "the loss to show")
        vest.accounts = ["02 Account 02 Instant", "01 Account 01"]  # right as it opens, wrong once refreshed
        open_tab(url, chrome.port)
        wait(lambda: "the page shows '01 Account 01'" in trader.health().why, "the wrong account to be seen")
        assert trader.health().codes == ("tab_lost",) and not any(isinstance(e, Resynced) for e in events)
        vest.accounts = ["02 Account 02 Instant"]
        [tab] = [t for t in list_targets(chrome.port) if t.url == url]
        session = connect_session(tab.ws_url)
        session.send("Page.reload")  # a person switches it back
        wait(lambda: trader.health().state == "ready", "the trader to be back")
        session.close()
        assert sum(isinstance(e, Resynced) for e in events) == 1


def test_a_crashed_tab_is_reloaded_even_if_it_crashes_again_while_logged_out(
    vest: FakeVest, chrome: Chrome, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("vestpy.trade.tab_finder.OPEN_AFTER_S", 1.0)
    url = vest.origin + PATH
    chrome.open_loaded(url)
    events: list[Event] = []

    def crash() -> None:
        [tab] = [t for t in list_targets(chrome.port) if t.url == url]
        session = connect_session(tab.ws_url)
        session.send("Page.crash")
        wait(lambda: (session.recv() or {}).get("method") == "Inspector.targetCrashed", "the crash")
        session.close()

    with connect(LIMITS, port=chrome.port, on_event=events.append) as trader:
        trader.stop("buy", D("0.0001"), D("27340"), sl=D("27300"), tp=D("27400"))
        vest.accounts = [LOGGED_OUT]
        crash()
        wait(lambda: "is it logged in?" in trader.health().why, "the reloaded page to be seen logged out")
        vest.accounts = ["02 Account 02 Instant"]
        crash()
        wait(lambda: any(isinstance(e, StillArmed) for e in events), "the stop to be armed on the reloaded tab")
        assert trader.health().state == "ready"
        assert len([t for t in list_targets(chrome.port) if t.url == url]) == 1
