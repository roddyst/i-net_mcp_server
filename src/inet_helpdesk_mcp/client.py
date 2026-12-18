"""Thin async wrapper around the i-net HelpDesk Ticket Web-API.

Documentation: https://docs.inetsoftware.de/helpdesk/help/webapi.ticket/p/ticket-web-api
"""

from __future__ import annotations

import asyncio
import json as jsonlib
import logging
import os
import ssl
from collections import OrderedDict
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

import httpx

from .config import RequestConfig
from .errors import ApiError, HelpdeskError, TransportError

logger = logging.getLogger(__name__)

USER_AGENT = "inet-helpdesk-mcp"

#: Status codes that mean "the HelpDesk is busy right now", not "your request was
#: wrong" - only these are retried, and only for GET.
RETRY_STATUS_CODES = frozenset({502, 503, 504})

#: Base of the exponential backoff between two attempts, in seconds.
RETRY_BACKOFF_SECONDS = 0.5

#: One attachment as it is handed to the Web-API: the JSON description plus the
#: raw bytes that are uploaded as ``attachment<N>``.
AttachmentUpload = tuple[dict[str, Any], bytes]


#: Collection endpoint of the knowledge base articles.
KB_ARTICLES_PATH = "/api/knowledgebase/articles"

#: Longest ticket or step id that is put into a request path.
MAX_ID_LENGTH = 128

#: Characters that would let an id leave its path segment: separators, the
#: start of a query or fragment, and percent signs (an already encoded "%2F").
_UNSAFE_ID_CHARACTERS = frozenset("/\\?#%")


def path_segment(value: Any, what: str = "ticket id") -> str:
    """Return *value* as exactly one segment of a request path.

    Ids come from the agent - and so, indirectly, from whatever text the agent
    has read. Put into the path unchecked, ``../../other/endpoint?`` would send
    the request, with the HelpDesk credentials, to any endpoint of the HelpDesk
    instead of the ticket API, also from a read-only server.
    """
    text = str(value).strip()
    if (
        not text
        or len(text) > MAX_ID_LENGTH
        or text in (".", "..")
        or any(char in _UNSAFE_ID_CHARACTERS or char.isspace() or not char.isprintable() for char in text)
    ):
        shown = text if len(text) <= 40 else text[:40] + "..."
        raise HelpdeskError(
            f"{shown!r} is not a valid {what}: pass the plain number or the encoded "
            "form from an email subject, without slashes or other URL characters."
        )
    return quote(text, safe="")


def build_ssl_verify(verify: str | bool) -> ssl.SSLContext | bool:
    """Turn a CA bundle path into the SSL context httpx expects.

    ``verify=<path>`` is deprecated in httpx, so the context is built here: the
    file (or directory) named by ``verify`` becomes the only trusted CA store.
    Booleans are passed through unchanged.
    """
    if not isinstance(verify, str):
        return verify
    if os.path.isdir(verify):
        return ssl.create_default_context(capath=verify)
    return ssl.create_default_context(cafile=verify)


class HelpdeskClient:
    """Talks to one i-net HelpDesk instance on behalf of one user."""

    def __init__(
        self,
        config: RequestConfig,
        *,
        timeout: float = 30.0,
        verify: str | bool = True,
        retries: int = 0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._config = config
        self._retries = max(0, retries)
        self._client = client or httpx.AsyncClient(
            base_url=config.base_url,
            timeout=timeout,
            verify=build_ssl_verify(verify),
            # Never follow redirects: the answer to a ticket request is not a
            # redirect, and following one would send the next request wherever
            # the answering host points - an internal address, for example.
            follow_redirects=False,
            auth=(
                (config.username, config.password)
                if config.username and config.password
                else None
            ),
            headers={"User-Agent": USER_AGENT, **config.auth_headers()},
        )

    async def __aenter__(self) -> "HelpdeskClient":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- low level ---------------------------------------------------------

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any | None = None,
        files: Any | None = None,
    ) -> Any:
        # Only GET is repeated: a second POST would create a second ticket or a
        # second editing step, which is worse than the error it tries to fix.
        attempts = self._retries + 1 if method.upper() == "GET" else 1
        for attempt in range(attempts):
            last = attempt + 1 == attempts
            try:
                response = await self._client.request(
                    method,
                    path,
                    params={k: v for k, v in (params or {}).items() if v is not None},
                    json=json,
                    files=files,
                )
            except httpx.HTTPError as exc:
                if last:
                    raise TransportError(
                        f"Could not reach the i-net HelpDesk at {self._config.base_url}: {exc}"
                    ) from exc
                await self._backoff(attempt, method, path, str(exc))
                continue

            if response.status_code in RETRY_STATUS_CODES and not last:
                await self._backoff(attempt, method, path, f"HTTP {response.status_code}")
                continue
            break

        if 300 <= response.status_code < 400:
            target = response.headers.get("location", "<no Location header>")
            raise TransportError(
                f"The i-net HelpDesk at {self._config.base_url} answered {method} {path} "
                f"with a redirect (HTTP {response.status_code}) to {target!r}. Redirects "
                "are not followed; configure the base URL the HelpDesk really listens "
                "on, including https:// and the port."
            )
        if response.status_code >= 400:
            raise ApiError(response.status_code, method, path, response.text)

        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text

    async def _backoff(self, attempt: int, method: str, path: str, reason: str) -> None:
        delay = RETRY_BACKOFF_SECONDS * (2**attempt)
        logger.debug(
            "Retrying %s %s in %.1fs after %s (attempt %d of %d).",
            method,
            path,
            delay,
            reason,
            attempt + 1,
            self._retries + 1,
        )
        await asyncio.sleep(delay)

    # -- ticket endpoints --------------------------------------------------

    async def search_tickets(
        self,
        query: str,
        *,
        limit: int | None = None,
        start: int | None = None,
        locale: str | None = None,
    ) -> Any:
        """POST /api/ticket/search"""
        payload: dict[str, Any] = {"query": query}
        if limit is not None:
            payload["limit"] = limit
        if start is not None:
            payload["start"] = start
        if locale:
            payload["locale"] = locale
        return await self._request("POST", "/api/ticket/search", json=payload)

    async def get_ticket(self, ticket_id: str, *, fields: str | None = None) -> Any:
        """GET /api/ticket/<ticket-id>"""
        return await self._request(
            "GET", f"/api/ticket/{path_segment(ticket_id)}", params={"fields": fields}
        )

    async def get_ticket_actions(self, ticket_id: str) -> Any:
        """GET /api/ticket/<ticket-id>/actions"""
        return await self._request("GET", f"/api/ticket/{path_segment(ticket_id)}/actions")

    async def get_ticket_steps(self, ticket_id: str, *, since: int | None = None) -> Any:
        """GET /api/ticket/<ticket-id>/steps"""
        return await self._request(
            "GET", f"/api/ticket/{path_segment(ticket_id)}/steps", params={"since": since}
        )

    async def get_ticket_step(
        self, ticket_id: str, step_id: str, *, fields: str | None = None
    ) -> Any:
        """GET /api/ticket/<ticket-id>/steps/<step-id>"""
        return await self._request(
            "GET",
            f"/api/ticket/{path_segment(ticket_id)}/steps/{path_segment(step_id, 'step id')}",
            params={"fields": fields},
        )

    # -- knowledge base endpoints ------------------------------------------

    async def search_articles(
        self,
        query: str | None = None,
        *,
        category_id: int | None = None,
        language: str | None = None,
        limit: int | None = None,
    ) -> Any:
        """GET /api/knowledgebase/articles"""
        return await self._request(
            "GET",
            KB_ARTICLES_PATH,
            params={
                "query": query or None,
                "categoryId": category_id,
                "language": language or None,
                "limit": limit,
            },
        )

    async def get_article(self, article_id: str, *, fields: str | None = None) -> Any:
        """GET /api/knowledgebase/articles/<article-id>"""
        return await self._request(
            "GET",
            f"{KB_ARTICLES_PATH}/{path_segment(article_id, 'article id')}",
            params={"fields": fields},
        )

    async def create_article(self, payload: Mapping[str, Any]) -> Any:
        """POST /api/knowledgebase/articles"""
        return await self._request("POST", KB_ARTICLES_PATH, json=dict(payload))

    async def update_article(self, article_id: str, payload: Mapping[str, Any]) -> Any:
        """PATCH /api/knowledgebase/articles/<article-id>"""
        return await self._request(
            "PATCH",
            f"{KB_ARTICLES_PATH}/{path_segment(article_id, 'article id')}",
            json=dict(payload),
        )

    # -- attachments and writing ticket endpoints --------------------------

    async def download_attachment(
        self,
        url: str,
        *,
        fallback_auth: tuple[str, str] | None = None,
        max_bytes: int,
    ) -> tuple[bytes, str | None, str]:
        """GET /<url> of an attachment, as listed in a step's ``attachments``.

        The files live in the web interface, not under /api, and it may refuse
        the bearer token with 401. Then the request is repeated once with
        *fallback_auth* (basic authentication). Returns the content, its content
        type and which credentials worked.
        """
        attempts: list[tuple[str, httpx.Auth | None]] = [("request credentials", None)]
        if fallback_auth:
            attempts.append(
                (f"web login {fallback_auth[0]}", httpx.BasicAuth(*fallback_auth))
            )
        path = "/" + url.lstrip("/")
        for index, (label, auth) in enumerate(attempts):
            extra = {"auth": auth} if auth is not None else {}
            try:
                async with self._client.stream("GET", path, **extra) as response:
                    if response.status_code == 401 and index + 1 < len(attempts):
                        continue
                    if 300 <= response.status_code < 400:
                        # Redirects are never followed (see __init__); the body of
                        # one must not be handed out as the file either.
                        raise TransportError(
                            f"The HelpDesk answered the download of {url!r} with a "
                            f"redirect (HTTP {response.status_code}) to "
                            f"{response.headers.get('location', '<no Location header>')!r}, "
                            "which is not followed."
                        )
                    if response.status_code >= 400:
                        await response.aread()
                        raise ApiError(response.status_code, "GET", path, response.text)
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise TransportError(
                                f"Attachment {url!r} is larger than "
                                f"{max_bytes // (1024 * 1024)} MB."
                            )
                        chunks.append(chunk)
                    return b"".join(chunks), response.headers.get("content-type"), label
            except httpx.HTTPError as exc:
                raise TransportError(
                    f"Could not download {url!r} from {self._config.base_url}: {exc}"
                ) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    async def create_ticket(
        self,
        payload: Mapping[str, Any],
        *,
        attachments: Sequence[AttachmentUpload] = (),
    ) -> Any:
        """POST /api/ticket/create"""
        return await self._post_with_attachments("/api/ticket/create", payload, attachments)

    async def apply_action(
        self,
        ticket_id: str,
        payload: Mapping[str, Any],
        *,
        attachments: Sequence[AttachmentUpload] = (),
    ) -> Any:
        """POST /api/ticket/<ticket-id>/apply"""
        return await self._post_with_attachments(
            f"/api/ticket/{path_segment(ticket_id)}/apply", payload, attachments
        )

    async def _post_with_attachments(
        self,
        path: str,
        payload: Mapping[str, Any],
        attachments: Sequence[AttachmentUpload],
    ) -> Any:
        if not attachments:
            return await self._request("POST", path, json=dict(payload))

        body = dict(payload)
        body["attachments"] = [description for description, _ in attachments]

        # The Web-API expects multipart/form-data with the JSON itself sent as a
        # file part named "json" and the files as attachment0, attachment1, ...
        files: list[tuple[str, tuple[str, bytes, str]]] = [
            ("json", ("json.txt", jsonlib.dumps(body).encode("utf-8"), "application/json"))
        ]
        for index, (description, content) in enumerate(attachments):
            name = str(description.get("name") or f"attachment{index}")
            files.append(
                (f"attachment{index}", (name, content, "application/octet-stream"))
            )
        return await self._request("POST", path, files=files)


#: How a pool builds one client. Kept injectable so the server can hand in its
#: own module level ``HelpdeskClient`` name, which the tests replace.
ClientFactory = Callable[..., HelpdeskClient]


class ClientPool:
    """Keeps one :class:`HelpdeskClient` per connection configuration alive.

    Building a client per tool call throws away the connection pool and, with
    basic authentication, opens a new session on the HelpDesk for every single
    request - the i-net documentation explicitly asks callers to reuse sessions
    instead. The pool is keyed by :class:`RequestConfig`, so different users of
    an HTTP deployment still never share a client.
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        verify: str | bool = True,
        retries: int = 0,
        max_size: int = 8,
        factory: ClientFactory | None = None,
    ) -> None:
        self._timeout = timeout
        self._verify = verify
        self._retries = retries
        self._max_size = max(1, max_size)
        self._factory: ClientFactory = factory or HelpdeskClient
        self._clients: "OrderedDict[RequestConfig, HelpdeskClient]" = OrderedDict()
        self._lock = asyncio.Lock()

    async def acquire(self, config: RequestConfig) -> HelpdeskClient:
        """The client for *config*, created on first use."""
        async with self._lock:
            client = self._clients.get(config)
            if client is not None:
                self._clients.move_to_end(config)
                return client

            client = self._factory(
                config,
                timeout=self._timeout,
                verify=self._verify,
                retries=self._retries,
            )
            self._clients[config] = client
            evicted = []
            while len(self._clients) > self._max_size:
                _, oldest = self._clients.popitem(last=False)
                evicted.append(oldest)

        for oldest in evicted:
            await oldest.aclose()
        return client

    async def aclose(self) -> None:
        """Close every pooled client; called when the server shuts down."""
        async with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            await client.aclose()
