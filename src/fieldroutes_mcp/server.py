"""fieldroutes_mcp MCP server.

Exposes the FieldRoutes pest-control / lawn-care API as MCP tools so Claude,
Cursor, or any MCP client can read and write customers, appointments,
subscriptions, routes, tickets (invoices), and notes.

Quick start::

    pip install -e .
    export FIELDROUTES_MCP_AUTHENTICATION_KEY=...
    export FIELDROUTES_MCP_AUTHENTICATION_TOKEN=...
    fieldroutes_mcp

Tool naming convention: ``<verb>_<entity>`` (e.g. ``search_customers``,
``create_note``). All tools return JSON strings; raise rather than return
error-shaped strings so FastMCP can mark ``isError=true`` on the wire.
"""
from __future__ import annotations

import json
import sys
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from .audit import audit_tool_call
from .client import FieldroutesClient
from .exceptions import (
    FieldroutesAPIError,
    FieldroutesAuthError,
    FieldroutesConnectionError,
    FieldroutesError,
    FieldroutesNotFoundError,
    FieldroutesRateLimitError,
)

log = structlog.get_logger(__name__)


def _format_error(e: Exception) -> str:
    """Render any Fieldroutes error as a human-readable string for tool outputs.

    We raise (never return) so FastMCP marks ``isError=true`` over the wire.
    This function exists only to format exception messages; raising is the
    tool-side action.
    """
    if isinstance(e, FieldroutesAuthError):
        return (
            "Authentication failed against FieldRoutes. "
            "Verify FIELDROUTES_MCP_AUTHENTICATION_KEY and "
            f"FIELDROUTES_MCP_AUTHENTICATION_TOKEN. Details: {e}"
        )
    if isinstance(e, FieldroutesNotFoundError):
        return f"Resource not found: {e}"
    if isinstance(e, FieldroutesRateLimitError):
        wait = f" Retry in {e.retry_after}s." if e.retry_after else ""
        return f"FieldRoutes rate limit hit.{wait} Slow down."
    if isinstance(e, FieldroutesConnectionError):
        return f"Network failure talking to FieldRoutes: {e}"
    if isinstance(e, FieldroutesAPIError):
        request_id = f" (request_id: {e.request_id})" if e.request_id else ""
        return f"FieldRoutes API error (HTTP {e.http_status}){request_id}: {e}"
    if isinstance(e, FieldroutesError):
        return f"FieldRoutes error: {e}"
    return f"Unexpected error: {e!r}"


def _json(data: Any) -> str:
    """Stable, agent-friendly JSON."""
    return json.dumps(data, indent=2, default=str, ensure_ascii=False)


mcp = FastMCP(
    "fieldroutes_mcp",
    instructions=(
        "Tools for the FieldRoutes pest-control / lawn-care operations "
        "platform. Search, get, create, and update customers, appointments, "
        "subscriptions, routes, tickets (invoices), and notes. Authentication "
        "uses two parallel fields (authenticationKey + authenticationToken) "
        "from https://app.fieldroutes.com (Settings -> API)."
    ),
)


def _client() -> FieldroutesClient:
    return FieldroutesClient()


# --- Diagnostics -----------------------------------------------------------


@mcp.tool()
async def health_check() -> str:
    """Verify FieldRoutes credentials work. Run this first if any tool errors."""
    with audit_tool_call("health_check", {}) as audit:
        client = _client()
        # Cheapest call: fetch a single office by ID 0 (always exists).
        payload = await client.call("office", "get", {"officeID": 0})
        sample = len(payload) if isinstance(payload, list) else 1
        out = _json({"status": "ok", "office_count_sample": sample})
        audit.set_result(out)
        return out


# --- Customers -------------------------------------------------------------


@mcp.tool()
async def search_customers(
    name: str | None = None,
    phone: str | None = None,
    email: str | None = None,
    balance_min: float | None = None,
    balance_age_days: int | None = None,
    office_id: int | None = None,
    include_data: bool = True,
) -> str:
    """Search FieldRoutes customers.

    All filter params are optional; omit to fetch the first batch. ``name``
    matches against first/last name using LIKE. ``balance_min`` and
    ``balance_age_days`` map to FieldRoutes' balance/balanceAge fields.

    Returns a JSON array of customer records (when include_data=True) or a
    list of customerIDs (when False). The FieldRoutes API caps search at
    50k IDs and resolved-data includes at 1k; for bigger pulls use the
    apiModule.fullResult pagination loop in the official docs.
    """
    params: dict[str, Any] = {}
    if name:
        params["name"] = name
    if phone:
        params["phone"] = phone
    if email:
        params["email"] = email
    if balance_min is not None:
        params["balance"] = {"operator": ">", "value": str(balance_min)}
    if balance_age_days is not None:
        params["balanceAge"] = {"operator": ">", "value": str(balance_age_days)}
    if office_id is not None:
        params["officeIDs"] = office_id
    if include_data:
        params["includeData"] = 1
    params["customerIDs"] = {"operator": "!=", "value": "0"}

    with audit_tool_call("search_customers", params) as audit:
        payload = await _client().call("customer", "search", params)
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def get_customer(customer_id: int) -> str:
    """Fetch one customer record by ID."""
    with audit_tool_call("get_customer", {"customer_id": customer_id}) as audit:
        payload = await _client().call("customer", "get", {"customerIDs": [customer_id]})
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def create_customer(
    first_name: str,
    last_name: str,
    phone: str | None = None,
    email: str | None = None,
    address: str | None = None,
    city: str | None = None,
    state: str | None = None,
    zip_code: str | None = None,
) -> str:
    """Create a new customer. Returns the new customerID.

    Required: first_name, last_name. At least one contact method (phone or
    email) is strongly recommended so office staff can reach the customer.
    """
    params: dict[str, Any] = {"fname": first_name, "lname": last_name}
    if phone:
        params["phone"] = phone
    if email:
        params["email"] = email
    if address:
        params["address"] = address
    if city:
        params["city"] = city
    if state:
        params["state"] = state
    if zip_code:
        params["zip"] = zip_code

    with audit_tool_call("create_customer", params) as audit:
        payload = await _client().call("customer", "create", params)
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def update_customer(customer_id: int, fields: dict[str, Any]) -> str:
    """Update an existing customer. ``fields`` is a partial customer dict
    (phone, email, address, balance, status, etc). Returns success boolean.
    """
    params = dict(fields)
    params["customerID"] = customer_id

    with audit_tool_call("update_customer", params) as audit:
        payload = await _client().call("customer", "update", params)
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Appointments ----------------------------------------------------------


@mcp.tool()
async def search_appointments(
    customer_id: int | None = None,
    office_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    status: int | None = None,
    include_data: bool = True,
) -> str:
    """Search appointments. ``date_from``/``date_to`` in ``YYYY-MM-DD HH:MM:SS`` format.

    status: 0=pending, 1=completed, 2=cancelled (verify against the live API
    once you have credentials).
    """
    params: dict[str, Any] = {}
    if customer_id is not None:
        params["customerID"] = customer_id
    if office_id is not None:
        params["officeID"] = office_id
    if date_from and date_to:
        params["date"] = {"operator": "BETWEEN", "value": [date_from, date_to]}
    elif date_from:
        params["date"] = {"operator": ">=", "value": date_from}
    if status is not None:
        params["status"] = status
    if include_data:
        params["includeData"] = 1

    with audit_tool_call("search_appointments", params) as audit:
        payload = await _client().call("appointment", "search", params)
        out = _json(payload)
        audit.set_result(out)
        return out


@mcp.tool()
async def cancel_appointment(appointment_id: int, reason: str) -> str:
    """Cancel an appointment with a free-text reason (e.g. 'customer request')."""
    params = {"appointmentID": appointment_id, "reason": reason}
    with audit_tool_call("cancel_appointment", params) as audit:
        payload = await _client().call("appointment", "cancel", params)
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Subscriptions ---------------------------------------------------------


@mcp.tool()
async def search_subscriptions(
    customer_id: int | None = None,
    active: int | None = None,
    include_data: bool = True,
) -> str:
    """Search recurring service subscriptions (pest-control plans, lawn-care contracts)."""
    params: dict[str, Any] = {}
    if customer_id is not None:
        params["customerID"] = customer_id
    if active is not None:
        params["active"] = active
    if include_data:
        params["includeData"] = 1
    with audit_tool_call("search_subscriptions", params) as audit:
        payload = await _client().call("subscription", "search", params)
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Routes ----------------------------------------------------------------


@mcp.tool()
async def search_routes(
    date: str | None = None,
    office_id: int | None = None,
    include_data: bool = True,
) -> str:
    """Search service routes. ``date`` in ``YYYY-MM-DD`` format."""
    params: dict[str, Any] = {}
    if date:
        params["date"] = date
    if office_id is not None:
        params["officeID"] = office_id
    if include_data:
        params["includeData"] = 1
    with audit_tool_call("search_routes", params) as audit:
        payload = await _client().call("route", "search", params)
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Tickets (invoices) ----------------------------------------------------


@mcp.tool()
async def search_tickets(
    customer_id: int | None = None,
    balance_min: float | None = None,
    include_data: bool = True,
) -> str:
    """Search tickets (FieldRoutes parlance for invoices)."""
    params: dict[str, Any] = {}
    if customer_id is not None:
        params["customerID"] = customer_id
    if balance_min is not None:
        params["balance"] = {"operator": ">", "value": str(balance_min)}
    if include_data:
        params["includeData"] = 1
    with audit_tool_call("search_tickets", params) as audit:
        payload = await _client().call("ticket", "search", params)
        out = _json(payload)
        audit.set_result(out)
        return out


# --- Notes -----------------------------------------------------------------


@mcp.tool()
async def create_note(
    entity: str,
    entity_id: int,
    body: str,
) -> str:
    """Create a note attached to a FieldRoutes entity.

    ``entity`` must be a note-targetable entity (e.g. ``customer``,
    ``ticket``, ``appointment``). Returns the new noteID.
    """
    params = {"noteEntity": entity, "entityID": entity_id, "note": body}
    with audit_tool_call("create_note", params) as audit:
        payload = await _client().call("note", "create", params)
        out = _json(payload)
        audit.set_result(out)
        return out


def main() -> None:
    try:
        mcp.run()
    except FieldroutesAuthError as e:
        log.error("server.auth_failed_on_start", error=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
