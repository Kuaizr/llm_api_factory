"""Disable ambient cookie state for pooled upstream HTTP clients."""

from http.cookiejar import Cookie, CookieJar
from typing import Any


class StatelessCookieJar(CookieJar):
    """Never persist response cookies or attach implicit request cookies.

    HTTPX accepts a stdlib CookieJar directly. These no-ops avoid a shared
    extract-and-clear window, including on streaming and concurrent requests.
    Explicit request Cookie headers still pass through HTTPX unchanged.
    """

    def extract_cookies(self, response: Any, request: Any) -> None:
        pass

    def set_cookie(self, cookie: Cookie) -> None:
        pass

    def add_cookie_header(self, request: Any) -> None:
        pass
