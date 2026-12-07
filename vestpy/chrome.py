"""python -m vestpy.chrome: open the dedicated Vest Chrome window (macOS or Windows).

A separate Chrome instance with its own profile (~/.vest-chrome, outside the
repo; it holds your Vest login) and the debugging port on 127.0.0.1 only. Your
everyday Chrome is untouched. The background-throttling flags keep the page
live when the window is covered or in the background.

On macOS it opens an empty window; open Vest tabs yourself and the tap finds
them. On Windows it runs chrome.exe with the same settings and opens the NQ
trade page itself, unless a tab is already on it (a restored one, or one left
open in a window already running).

--install-app (macOS) writes ~/Applications/Vest Chrome.app, a one-click
launcher with the same settings, for the Dock.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from vestpy.cdp import DEBUG_PORT, ORIGIN, Target, list_targets, open_tab

PROFILE_DIR = Path.home() / ".vest-chrome"
APP_PATH = Path.home() / "Applications" / "Vest Chrome.app"
CHROME_ICON = Path("/Applications/Google Chrome.app/Contents/Resources/app.icns")
NQ_PAGE = f"{ORIGIN}/trade/NAS100-PERP"
POLL_S = 0.5
POLLS = 30

# Where Chrome's installer puts chrome.exe: for all users (Program Files, or Program Files (x86)
# for an older 32-bit install), then for one user (LocalAppData).
WINDOWS_INSTALLS = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def chrome_flags(port: int) -> list[str]:
    return [
        f"--user-data-dir={PROFILE_DIR}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]


def find_chrome_exe(env: Mapping[str, str] = os.environ) -> Path:
    looked: list[str] = []
    for var in WINDOWS_INSTALLS:
        base = env.get(var)
        if not base:
            continue
        exe = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        if exe.is_file():
            return exe
        looked.append(str(exe))
    raise FileNotFoundError(f"no Google Chrome: looked for chrome.exe at {', '.join(looked) or 'nowhere'}")


def chrome_command(port: int, platform: str = sys.platform) -> list[str]:
    if platform == "darwin":
        start = ["open", "-na", "Google Chrome", "--args"]
    elif platform == "win32":
        start = [str(find_chrome_exe())]
    else:
        raise OSError(f"vestpy.chrome runs on macOS or Windows, not {platform}")
    return start + chrome_flags(port)


def _start(cmd: list[str], platform: str) -> None:
    if platform == "win32":
        # chrome.exe is the browser itself and runs until the window closes, unlike `open`, so
        # it is started without waiting for it, apart from this console.
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        )
    else:
        subprocess.run(cmd, check=True)


def _tabs(port: int) -> list[Target] | None:
    """The open tabs, or None while the debugging port is closed."""
    try:
        return list_targets(port)
    except OSError:
        return None


def _first_tabs(port: int) -> list[Target] | None:
    """The tabs of a Chrome just started, once it lists one: its restored tabs come with its
    first window, so looking sooner could miss a restored page and open it a second time.
    None if the debugging port never opens."""
    tabs = None
    for _ in range(POLLS):
        tabs = _tabs(port)
        if tabs:
            return tabs
        time.sleep(POLL_S)
    return tabs


def _on_page(tab_url: str, page: str) -> bool:
    tab, want = urlsplit(tab_url), urlsplit(page)
    return (tab.scheme, tab.netloc, tab.path.rstrip("/")) == (want.scheme, want.netloc, want.path.rstrip("/"))


def install_app(port: int) -> Path:
    shell = " ".join(shlex.quote(part) for part in chrome_command(port, "darwin"))
    script = 'do shell script "' + shell.replace("\\", "\\\\").replace('"', '\\"') + '"'
    APP_PATH.parent.mkdir(parents=True, exist_ok=True)
    if APP_PATH.exists():
        shutil.rmtree(APP_PATH)
    subprocess.run(["osacompile", "-o", str(APP_PATH), "-e", script], check=True)
    if CHROME_ICON.exists():
        resources = APP_PATH / "Contents" / "Resources"
        shutil.copyfile(CHROME_ICON, resources / "applet.icns")
        (resources / "Assets.car").unlink(missing_ok=True)
        info = APP_PATH / "Contents" / "Info.plist"
        with info.open("rb") as f:
            plist: dict[str, object] = plistlib.load(f)
        plist.pop("CFBundleIconName", None)
        with info.open("wb") as f:
            plistlib.dump(plist, f)
        subprocess.run(["codesign", "--force", "--sign", "-", str(APP_PATH)], check=True, capture_output=True)
        APP_PATH.touch()
    return APP_PATH


def main(argv: list[str] | None = None, platform: str = sys.platform) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.chrome", description=__doc__)
    p.add_argument("--port", type=int, default=DEBUG_PORT)
    p.add_argument(
        "--url", default=None,
        help="a page to open (default: the NQ trade page on Windows, an empty window on macOS)",
    )
    p.add_argument("--install-app", action="store_true", help="macOS: write ~/Applications/Vest Chrome.app and exit")
    args = p.parse_args(argv)
    port = int(args.port)
    if args.install_app:
        if platform != "darwin":
            print("--install-app makes a macOS app; elsewhere, run python -m vestpy.chrome")
            return 1
        path = install_app(port)
        print(f"installed {path}; drag it from ~/Applications to the Dock")
        return 0
    url: str | None = args.url or (NQ_PAGE if platform == "win32" else None)
    tabs = _tabs(port)
    if tabs is not None:
        print(f"the debug Chrome is already running on port {port}")
    else:
        try:
            cmd = chrome_command(port, platform)
        except OSError as e:
            print(e)
            return 1
        _start(cmd, platform)
        tabs = _first_tabs(port)
        if tabs is None:
            print("Chrome started but its debugging port did not open; is another Chrome using this profile?")
            return 1
        print(f"Vest Chrome is up (profile {PROFILE_DIR}, debugging port 127.0.0.1:{port})")
    if url and not any(_on_page(t.url, url) for t in tabs):
        try:
            open_tab(url, port)
        except OSError as e:
            print(f"couldn't open {url}: {e}")
            return 1
        print(f"opened {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
