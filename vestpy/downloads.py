"""The page's own downloads, read back from Chrome: nothing more is asked of Vest.

Chrome tells of each request the page makes (`Network.requestWillBeSent`) and of how it ends
(`Network.loadingFinished`, or `Network.loadingFailed`). A request whose URL `wanted` picks is
followed: once it has finished, Chrome is asked for the body it kept
(`Network.getResponseBody`), and `got` hears it, or why it can't be had (the download failed,
or Chrome didn't give it back). `got` hears once of each request followed.

The tab's reader hands it the messages it has no other use for, on the reader's own thread:
the one thread that may send on the session (`vestpy.cdp.TabReader`).
"""

from __future__ import annotations

from collections.abc import Callable

from vestpy.cdp import CdpSession, child, params


class Downloads:
    def __init__(self, wanted: Callable[[str], bool], got: Callable[[str | None, str | None], None]) -> None:
        self._wanted = wanted
        self._got = got  # (body, None), or (None, why it can't be had)
        self._loading: set[str] = set()  # the requests followed, still loading (request ids)
        self._asked: dict[int, str] = {}  # bodies asked of Chrome: command id -> request id

    def received(self, message: dict[str, object], session: CdpSession | None) -> None:
        """A message from the tab. Anything but a download it follows, or Chrome's answer about
        one, is left alone."""
        method, p = message.get("method"), params(message)
        request = str(p.get("requestId", ""))
        if method == "Network.requestWillBeSent":
            url = child(p, "request").get("url")
            if isinstance(url, str) and self._wanted(url):
                self._loading.add(request)
        elif method == "Network.loadingFailed" and request in self._loading:
            self._loading.discard(request)
            self._got(None, f"the download failed: {p.get('errorText')}")
        elif method == "Network.loadingFinished" and request in self._loading and session is not None:
            self._loading.discard(request)
            self._asked[session.send("Network.getResponseBody", {"requestId": request})] = request
        elif method is None:
            command = message.get("id")
            if isinstance(command, int) and self._asked.pop(command, None) is not None:
                self._answered(message)

    def _answered(self, message: dict[str, object]) -> None:
        """Chrome's answer to asking for a body."""
        result, error = child(message, "result"), child(message, "error")
        body = result.get("body")
        if result.get("base64Encoded") or not isinstance(body, str):
            self._got(None, f"Chrome didn't give it back ({error.get('message') or 'not as text'})")
        else:
            self._got(body, None)
