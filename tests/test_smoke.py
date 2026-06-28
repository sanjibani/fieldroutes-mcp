"""Smoke tests for fieldroutes_mcp.

The FieldRoutes API has an unusual shape: every call is a POST to
``/{entity}/{action}`` with auth fields in the body, returning a
``{success, result, errorMessage}`` envelope. Tests mock the underlying
httpx transport with respx to exercise the dispatch and retry logic
without hitting the real API.
"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from fieldroutes_mcp import (
    FieldroutesAPIError,
    FieldroutesAuthError,
    FieldroutesClient,
    FieldroutesConnectionError,
    FieldroutesNotFoundError,
    FieldroutesRateLimitError,
    __version__,
)
from fieldroutes_mcp.audit import audit_tool_call
from fieldroutes_mcp.server import _format_error

# --- Fixtures -------------------------------------------------------------


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIELDROUTES_MCP_AUTHENTICATION_KEY", "test-key")
    monkeypatch.setenv("FIELDROUTES_MCP_AUTHENTICATION_TOKEN", "test-token")


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> FieldroutesClient:
    _env(monkeypatch)
    return FieldroutesClient()


@pytest.fixture
async def aclient(client: FieldroutesClient) -> AsyncIterator[FieldroutesClient]:
    try:
        yield client
    finally:
        await client.aclose()


# --- Version + env validation -------------------------------------------


def test_version_string() -> None:
    assert isinstance(__version__, str)
    assert __version__.count(".") >= 1


def test_missing_credentials_raises_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FIELDROUTES_MCP_AUTHENTICATION_KEY", raising=False)
    monkeypatch.delenv("FIELDROUTES_MCP_AUTHENTICATION_TOKEN", raising=False)
    with pytest.raises(FieldroutesAuthError) as exc_info:
        FieldroutesClient()
    assert "credentials missing" in str(exc_info.value).lower()
    assert "FIELDROUTES_MCP_AUTHENTICATION_KEY" in str(exc_info.value)


def test_missing_only_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FIELDROUTES_MCP_AUTHENTICATION_KEY", "test-key")
    monkeypatch.delenv("FIELDROUTES_MCP_AUTHENTICATION_TOKEN", raising=False)
    with pytest.raises(FieldroutesAuthError):
        FieldroutesClient()


def test_client_uses_env_when_no_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _env(monkeypatch)
    c = FieldroutesClient()
    assert c._auth_key == "test-key"
    assert c._auth_token == "test-token"


# --- Async lifecycle -----------------------------------------------------


@pytest.mark.asyncio
async def test_client_aclose_closes_underlying_httpx_client(
    aclient: FieldroutesClient,
) -> None:
    assert not aclient._client.is_closed
    await aclient.aclose()
    assert aclient._client.is_closed


# --- Envelope validation -------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_success_false_envelope_raises_api_error(
    aclient: FieldroutesClient,
) -> None:
    """FieldRoutes wraps success=false in an HTTP 200 envelope."""
    respx.post("https://api.pestroutes.com/api/customer/get").mock(
        return_value=httpx.Response(
            200,
            json={"success": False, "errorMessage": "customerID 99 not found"},
        )
    )
    with pytest.raises(FieldroutesAPIError) as exc_info:
        await aclient.call("customer", "get", {"customerIDs": [99]})
    assert "customerID 99 not found" in str(exc_info.value)
    assert exc_info.value.body == {
        "success": False,
        "errorMessage": "customerID 99 not found",
    }


@pytest.mark.asyncio
@respx.mock
async def test_2xx_success_envelope_returns_payload(
    aclient: FieldroutesClient,
) -> None:
    respx.post("https://api.pestroutes.com/api/customer/get").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "result": [{"customerID": 1, "fname": "John"}]},
        )
    )
    payload = await aclient.call("customer", "get", {"customerIDs": [1]})
    assert payload["result"][0]["fname"] == "John"


@pytest.mark.asyncio
@respx.mock
async def test_auth_fields_in_request_body(aclient: FieldroutesClient) -> None:
    """Client must inject authenticationKey + authenticationToken into body."""
    route = respx.post("https://api.pestroutes.com/api/customer/get").mock(
        return_value=httpx.Response(200, json={"success": True, "result": []})
    )
    await aclient.call("customer", "get", {"customerIDs": [1]})
    sent = route.calls.last.request
    body = json.loads(sent.content)
    assert body["authenticationKey"] == "test-key"
    assert body["authenticationToken"] == "test-token"
    assert body["customerIDs"] == [1]


# --- HTTP error mapping --------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_404_raises_not_found(aclient: FieldroutesClient) -> None:
    respx.post("https://api.pestroutes.com/api/customer/get").mock(
        return_value=httpx.Response(404, text="not found")
    )
    with pytest.raises(FieldroutesNotFoundError) as exc_info:
        await aclient.call("customer", "get", {"customerIDs": [99]})
    assert exc_info.value.http_status == 404


@pytest.mark.asyncio
@respx.mock
async def test_429_includes_retry_after(aclient: FieldroutesClient) -> None:
    respx.post("https://api.pestroutes.com/api/customer/search").mock(
        return_value=httpx.Response(
            429, headers={"retry-after": "2.5"}, text="slow down"
        )
    )
    aclient._max_retries = 0
    with pytest.raises(FieldroutesRateLimitError) as exc_info:
        await aclient.call("customer", "search", {})
    assert exc_info.value.retry_after == 2.5


@pytest.mark.asyncio
@respx.mock
async def test_500_captures_request_id(aclient: FieldroutesClient) -> None:
    respx.post("https://api.pestroutes.com/api/customer/search").mock(
        return_value=httpx.Response(
            500, headers={"x-request-id": "req-abc"}, text="boom"
        )
    )
    aclient._max_retries = 0
    with pytest.raises(FieldroutesAPIError) as exc_info:
        await aclient.call("customer", "search", {})
    assert exc_info.value.request_id == "req-abc"


@pytest.mark.asyncio
@respx.mock
async def test_connection_error_wrapped(aclient: FieldroutesClient) -> None:
    respx.post("https://api.pestroutes.com/api/customer/get").mock(
        side_effect=httpx.ConnectError("DNS failure")
    )
    aclient._max_retries = 0
    with pytest.raises(FieldroutesConnectionError):
        await aclient.call("customer", "get", {"customerIDs": [1]})


# --- Retry behaviour -----------------------------------------------------


@pytest.mark.asyncio
@respx.mock
async def test_5xx_eventually_succeeds_after_retry(aclient: FieldroutesClient) -> None:
    route = respx.post("https://api.pestroutes.com/api/customer/get").mock(
        side_effect=[
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="unavailable"),
            httpx.Response(200, json={"success": True, "result": [{"customerID": 1}]}),
        ]
    )
    aclient._max_retries = 3
    payload = await aclient.call("customer", "get", {"customerIDs": [1]})
    assert payload["result"][0]["customerID"] == 1
    assert route.call_count == 3


# --- Error formatter -----------------------------------------------------


def test_format_error_auth_lists_both_env_vars() -> None:
    msg = _format_error(FieldroutesAuthError("bad"))
    assert "FIELDROUTES_MCP_AUTHENTICATION_KEY" in msg
    assert "FIELDROUTES_MCP_AUTHENTICATION_TOKEN" in msg


def test_format_error_404_says_not_found() -> None:
    msg = _format_error(FieldroutesNotFoundError("missing"))
    assert "not found" in msg.lower()


def test_format_error_429_includes_retry_after() -> None:
    msg = _format_error(FieldroutesRateLimitError("slow", retry_after=5.0))
    assert "5.0" in msg or "5s" in msg


def test_format_error_connection_says_network() -> None:
    msg = _format_error(FieldroutesConnectionError("dns"))
    assert "network" in msg.lower()


def test_format_error_generic() -> None:
    msg = _format_error(ValueError("nope"))
    assert "unexpected" in msg.lower()


def test_error_repr_includes_structured_fields() -> None:
    err = FieldroutesAPIError("boom", http_status=500, request_id="req-1")
    r = repr(err)
    assert "http_status=500" in r
    assert "request_id='req-1'" in r


# --- Audit logger --------------------------------------------------------


def test_audit_emits_jsonl_on_success(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("noop", {"x": 1}) as audit:
        audit.set_result("done")
    err = capsys.readouterr().err
    record = json.loads(err.strip().splitlines()[-1])
    assert record["tool"] == "noop"
    assert record["args"] == {"x": 1}
    assert record["result_size"] == len(b"done")
    assert record["is_error"] is False


def test_audit_records_error_type(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(RuntimeError), audit_tool_call("boom", {}):
        raise RuntimeError("kapow")
    err = capsys.readouterr().err
    record = json.loads(err.strip().splitlines()[-1])
    assert record["is_error"] is True
    assert record["error_type"] == "RuntimeError"


def test_audit_redacts_secret_fields(capsys: pytest.CaptureFixture[str]) -> None:
    with audit_tool_call("login", {"username": "alice", "password": "s3cret"}) as audit:
        audit.set_result("ok")
    err = capsys.readouterr().err
    record = json.loads(err.strip().splitlines()[-1])
    assert record["args"]["password"] == "***REDACTED***"
