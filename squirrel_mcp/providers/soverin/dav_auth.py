"""Credentials that stay on the account's own DAV servers.

The CardDAV login is the mailbox password (the same one IMAP and SMTP use), so
the HTTP client must never hand it to a host the account did not name. This is
the HTTP-layer half of that rule; the provider's half is that a tool argument
only ever resolves to a URL the server itself listed.
"""

from __future__ import annotations

from typing import Generator, Optional, Set, Tuple

import httpx

from ..protocol import ProviderError

_DEFAULT_PORTS = {"http": 80, "https": 443}

Origin = Tuple[str, str, Optional[int]]


def origin_of(url) -> Origin:
    """``(scheme, host, port)`` with the default port spelled out."""
    u = httpx.URL(str(url))
    return (u.scheme, u.host, u.port or _DEFAULT_PORTS.get(u.scheme))


class OriginBoundAuth(httpx.Auth):
    """Basic auth that only ever goes to an origin this account trusts.

    ``origins`` is shared with the provider, which adds to it as discovery
    learns where the account's address books live. Any other origin is refused
    before a byte is sent, whatever URL a tool argument or a server response
    held. httpx applies auth to the first request only and strips the header on
    a redirect to another origin, so a redirect cannot carry it out either.
    """

    def __init__(self, username: str, password: str, origins: Set[Origin]):
        self._basic = httpx.BasicAuth(username, password)
        self._origins = origins

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        if origin_of(request.url) not in self._origins:
            raise ProviderError(
                f"Refusing to send CardDAV credentials to {request.url.host}: "
                "not this account's CardDAV server"
            )
        yield from self._basic.auth_flow(request)
