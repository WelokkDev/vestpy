"""The page's own downloads, read back from Chrome (`Network.getResponseBody`): nothing is asked of Vest.

Fed by the tab's reader on its own thread, the only one that may send on the session. Only a
2xx answer is read: anything else is told like a download that failed, so an error page is
never taken for data.
"""

from __future__ import annotations

from collections.abc import Callable

from vestpy.cdp import CdpSession, child, params


class Downloads[T]:
    def __init__(self, wanted: Callable[[str], T | None], got: Callable[[str | None, str | None, T], None]) -> None:
        self._wanted = wanted  # a tag for a download to read, kept with it; None for the others
        self._got = got  # (body, None, tag), or (None, why it can't be had, tag)
        self._loading: dict[str, tuple[T, object]] = {}  # request id -> (tag, its HTTP status once known)
        self._asked: dict[int, T] = {}  # command id -> tag

    def received(self, message: dict[str, object], session: CdpSession | None) -> None:
        method, p = message.get("method"), params(message)
        request = str(p.get("requestId", ""))
        if method == "Network.requestWillBeSent":
            url = child(p, "request").get("url")
            tag = self._wanted(url) if isinstance(url, str) else None
            if tag is not None:
                self._loading[request] = (tag, None)
        elif method == "Network.responseReceived" and request in self._loading:
            self._loading[request] = (self._loading[request][0], child(p, "response").get("status"))
        elif method == "Network.loadingFailed" and request in self._loading:
            tag, _ = self._loading.pop(request)
            self._got(None, f"the download failed: {p.get('errorText')}", tag)
        elif method == "Network.loadingFinished" and request in self._loading and session is not None:
            tag, status = self._loading.pop(request)
            if isinstance(status, int | float) and not 200 <= status < 300:
                self._got(None, f"Vest answered {status:g}", tag)
            else:
                self._asked[session.send("Network.getResponseBody", {"requestId": request})] = tag
        elif method is None:
            command = message.get("id")
            if isinstance(command, int) and command in self._asked:
                self._answered(message, self._asked.pop(command))

    def forget(self) -> None:
        """The session is gone: its downloads won't be answered, and the next one numbers its
        commands from 1 again."""
        self._loading.clear()
        self._asked.clear()

    def _answered(self, message: dict[str, object], tag: T) -> None:
        result, error = child(message, "result"), child(message, "error")
        body = result.get("body")
        if result.get("base64Encoded") or not isinstance(body, str):
            self._got(None, f"Chrome didn't give it back ({error.get('message') or 'not as text'})", tag)
        else:
            self._got(body, None, tag)
