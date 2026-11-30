"""python -m vestpy.chrome: open the dedicated Vest Chrome window (macOS).

A separate Chrome instance with its own profile (~/.vest-chrome, outside the
repo; it holds your Vest login) and the debugging port on 127.0.0.1 only. Your
everyday Chrome is untouched. The background-throttling flags keep the page
live when the window is covered or in the background. It opens an empty
window; open Vest tabs yourself and the tap finds them.

--install-app writes ~/Applications/Vest Chrome.app, a one-click launcher
with the same settings, for the Dock.
"""

from __future__ import annotations

import argparse
import plistlib
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
from pathlib import Path

from vestpy.cdp import DEBUG_PORT, list_targets

PROFILE_DIR = Path.home() / ".vest-chrome"
APP_PATH = Path.home() / "Applications" / "Vest Chrome.app"
CHROME_ICON = Path("/Applications/Google Chrome.app/Contents/Resources/app.icns")


def chrome_command(port: int, url: str | None = None) -> list[str]:
    cmd = [
        "open", "-na", "Google Chrome", "--args",
        f"--user-data-dir={PROFILE_DIR}",
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]
    return cmd + [url] if url else cmd


def _port_open(port: int) -> bool:
    try:
        list_targets(port)
    except (urllib.error.URLError, OSError):
        return False
    return True


def install_app(port: int) -> Path:
    shell = " ".join(shlex.quote(part) for part in chrome_command(port))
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


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m vestpy.chrome", description=__doc__)
    p.add_argument("--port", type=int, default=DEBUG_PORT)
    p.add_argument("--url", default=None, help="a page to open (default: an empty window)")
    p.add_argument("--install-app", action="store_true", help="write ~/Applications/Vest Chrome.app and exit")
    args = p.parse_args(argv)
    port = int(args.port)
    if args.install_app:
        path = install_app(port)
        print(f"installed {path}; drag it from ~/Applications to the Dock")
        return 0
    if _port_open(port):
        print(f"the debug Chrome is already running on port {port}")
        return 0
    subprocess.run(chrome_command(port, args.url), check=True)
    for _ in range(30):
        if _port_open(port):
            print(f"Vest Chrome is up (profile {PROFILE_DIR}, debugging port 127.0.0.1:{port})")
            return 0
        time.sleep(0.5)
    print("Chrome started but its debugging port did not open; is another Chrome using this profile?")
    return 1


if __name__ == "__main__":
    sys.exit(main())
