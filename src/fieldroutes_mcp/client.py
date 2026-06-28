"""Async client for the FieldRoutes API.

The FieldRoutes API is unusual: every endpoint is a POST to
``{base_url}/{entity}/{action}`` with a JSON body that includes both
``authenticationKey`` and ``authenticationToken`` as request fields (not HTTP
headers). Responses are always JSON of the shape::

    {
        "success": true|false,
        "result": <id or scalar>,         # for create/get/single-result
        "errorMessage": "...",            # when success=false
        "propertyNameData": "...",        # for search returns a list of IDs
        "<listProperty>": [...]           # when includeData=1, resolved objects
    }

Reference: https://fieldroutes.dev/examples (apiModule.call / apiModule.search).

Built on the same shared-httpx-pool + typed-exception + dispatch-table patterns
as every other MCP in this monorepo.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import random
import time
from typing import Any

import httpx
import structlog

from . import __version__
from .exceptions import (
    FieldroutesAPIError,
    FieldroutesAuthError,
    FieldroutesConnectionError,
    FieldroutesError,
    FieldroutesNotFoundError,
    FieldroutesRateLimitError,
)

log = structlog.get_logger(__name__)


# --- Configuration ---------------------------------------------------------

# FieldRoutes serves a multi-tenant base per-office, so the default points at
# the public demo environment; production tenants override via env var.
DEFAULT_BASE_URL = "https://api.pestroutes.com/api"
DEFAULT_TIMEOUT = 30.0

DEFAULT_MAX_CONNECTIONS = 100
DEFAULT_MAX_KEEPALIVE_CONNECTIONS = 20
DEFAULT_KEEPALIVE_EXPIRY = 30.0

DEFAULT_MAX_RETRIES = 3
DEFAULT_BASE_RETRY_DELAY = 0.5
DEFAULT_MAX_RETRY_DELAY = 30.0

RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})


# --- Dispatch table --------------------------------------------------------


from collections.abc import Callable  # noqa: E402  (placement for top-down reading)


def _extract_request_id(response: httpx.Response) -> str | None:
    rid = (
        response.headers.get("x-request-id")
        or response.headers.get("x-amzn-requestid")
        or response.headers.get("request-id")
    )
    return str(rid) if rid is not None else None


def _safe_json_or_text(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text


def _parse_retry_after(response: httpx.Response) -> float | None:
    with contextlib.suppress(ValueError, TypeError):
        ra_header = response.headers.get("retry-after")
        if ra_header:
            return float(ra_header)
    return None


def _msg_not_found(r: httpx.Response) -> str:
    return f"FieldRoutes resource not found: {r.url}"


def _msg_auth(r: httpx.Response) -> str:
    return (
        f"FieldRoutes rejected the request (HTTP {r.status_code}). "
        "Verify FIELDROUTES_MCP_AUTHENTICATION_KEY and FIELDROUTES_MCP_AUTHENTICATION_TOKEN."
    )


def _msg_rate_limit(_: httpx.Response) -> str:
    return "FieldRoutes rate limit hit (HTTP 429). Slow down."


def _msg_server_error(r: httpx.Response) -> str:
    return f"FieldRoutes server error (HTTP {r.status_code})"


_STATUS_DISPATCH: list[
    tuple[
        Callable[[int], bool],
        type[FieldroutesError],
        Callable[[httpx.Response], str],
    ]
] = [
    (lambda c: c == 404, FieldroutesNotFoundError, _msg_not_found),
    (lambda c: c in (401, 403), FieldroutesAuthError, _msg_auth),
    (lambda c: c == 429, FieldroutesRateLimitError, _msg_rate_limit),
    (lambda c: 500 <= c < 600, FieldroutesAPIError, _msg_server_error),
]


# --- Retry helpers ---------------------------------------------------------


def _retry_delay(attempt: int, retry_after: float | None = None) -> float:
    if retry_after is not None:
        return min(float(retry_after), DEFAULT_MAX_RETRY_DELAY)
    delay = min(DEFAULT_BASE_RETRY_DELAY * (2 ** attempt), DEFAULT_MAX_RETRY_DELAY)
    return float(delay * random.uniform(0.5, 1.0))


# --- Client ----------------------------------------------------------------


class FieldroutesClient:
    """Async client for the FieldRoutes pest-control / lawn-care API.

    Authentication uses two parallel fields (``authenticationKey`` and
    ``authenticationToken``) sent on every request body. Generate a pair at
    https://app.fieldroutes.com (Settings -> API).
    """

    def __init__(
        self,
        authentication_key: str | None = None,
        authentication_token: str | None = None,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ) -> None:
        authentication_key = authentication_key or os.environ.get(
            "FIELDROUTES_MCP_AUTHENTICATION_KEY"
        )
        authentication_token = authentication_token or os.environ.get(
            "FIELDROUTES_MCP_AUTHENTICATION_TOKEN"
        )

        if not authentication_key or not authentication_token:
            raise FieldroutesAuthError(
                "FieldRoutes credentials missing. Set both "
                "FIELDROUTES_MCP_AUTHENTICATION_KEY and "
                "FIELDROUTES_MCP_AUTHENTICATION_TOKEN."
            )

        self._auth_key: str = authentication_key
        self._auth_token: str = authentication_token
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries

        transport = httpx.AsyncHTTPTransport(retries=3)
        limits = httpx.Limits(
            max_connections=DEFAULT_MAX_CONNECTIONS,
            max_keepalive_connections=DEFAULT_MAX_KEEPALIVE_CONNECTIONS,
            keepalive_expiry=DEFAULT_KEEPALIVE_EXPIRY,
        )
        timeout_obj = httpx.Timeout(
            timeout, connect=10.0, read=timeout, write=10.0, pool=5.0
        )
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout_obj,
            limits=limits,
            transport=transport,
            headers={
                "User-Agent": f"fieldroutes_mcp/{__version__}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            follow_redirects=False,
        )

    # --- context manager --------------------------------------------------

    async def __aenter__(self) -> FieldroutesClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- core request -----------------------------------------------------

    async def call(
        self,
        entity: str,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Invoke ``POST /{entity}/{action}`` with auth fields injected.

        Returns the parsed JSON body. Raises a typed exception when the
        upstream returns ``success=false`` (HTTP is still 200 in this case;
        FieldRoutes uses the JSON envelope, not HTTP status, to signal errors).
        """
        body = dict(params or {})
        body["authenticationKey"] = self._auth_key
        body["authenticationToken"] = self._auth_token

        last_exc: FieldroutesError | None = None
        for attempt in range(self._max_retries + 1):
            url_path = f"/{entity}/{action}"
            t0 = time.monotonic()
            try:
                response = await self._client.post(url_path, json=body)
            except httpx.HTTPError as exc:
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise FieldroutesConnectionError(
                    f"Network failure calling FieldRoutes {entity}/{action}: {exc}"
                ) from exc

            duration_ms = (time.monotonic() - t0) * 1000
            log.info(
                "fr.request",
                entity=entity,
                action=action,
                status=response.status_code,
                duration_ms=round(duration_ms, 1),
            )

            # Transport-level retry on retryable HTTP codes.
            if response.status_code in RETRYABLE_STATUS_CODES and attempt < self._max_retries:
                delay = _retry_delay(attempt, _parse_retry_after(response))
                await asyncio.sleep(delay)
                continue

            # 2xx: parse JSON envelope and validate.
            if 200 <= response.status_code < 300:
                try:
                    payload = response.json()
                except ValueError:
                    raise FieldroutesAPIError(
                        f"FieldRoutes returned non-JSON 2xx for {entity}/{action}",
                        http_status=response.status_code,
                        request_id=_extract_request_id(response),
                        body=response.text,
                    ) from None
                return self._validate_envelope(
                    payload, entity, action, _extract_request_id(response)
                )

            # Non-2xx: dispatch via table.
            try:
                self._raise_for_status(response)
            except FieldroutesRateLimitError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    delay = _retry_delay(attempt, exc.retry_after)
                    await asyncio.sleep(delay)
                    continue
                raise
            except (FieldroutesAPIError, FieldroutesAuthError, FieldroutesNotFoundError):
                raise
            except FieldroutesError as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    await asyncio.sleep(_retry_delay(attempt))
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    # --- envelope validation ---------------------------------------------

    @staticmethod
    def _validate_envelope(
        payload: Any,
        entity: str,
        action: str,
        request_id: str | None,
    ) -> Any:
        """FieldRoutes wraps every response in ``{success, result, errorMessage}``.

        Even on HTTP 200 the upstream may set ``success=false`` — translate
        that into a typed exception so callers don't have to.
        """
        if not isinstance(payload, dict):
            return payload
        if payload.get("success") is False:
            msg = payload.get("errorMessage") or "unknown FieldRoutes error"
            raise FieldroutesAPIError(
                f"FieldRoutes {entity}/{action} failed: {msg}",
                http_status=200,
                request_id=request_id,
                body=payload,
            )
        return payload

    def _raise_for_status(self, response: httpx.Response) -> None:
        request_id = _extract_request_id(response)
        body = _safe_json_or_text(response)
        retry_after = _parse_retry_after(response)

        for matcher, exc_cls, msg_fn in _STATUS_DISPATCH:
            if matcher(response.status_code):
                if exc_cls is FieldroutesRateLimitError:
                    raise exc_cls(
                        msg_fn(response),
                        http_status=response.status_code,
                        request_id=request_id,
                        body=body,
                        retry_after=retry_after,
                    )
                raise exc_cls(
                    msg_fn(response),
                    http_status=response.status_code,
                    request_id=request_id,
                    body=body,
                )

        raise FieldroutesAPIError(
            f"FieldRoutes returned HTTP {response.status_code}",
            http_status=response.status_code,
            request_id=request_id,
            body=body,
        )

    # --- resource methods (added below by domain-specific code) -----------
