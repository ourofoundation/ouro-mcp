"""Route execution + action polling tools — the killer feature."""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Annotated, Any, Literal, Optional

from mcp.server.fastmcp import Context, FastMCP
from pydantic import Field

from ouro import ConflictError

from ouro_mcp.errors import handle_ouro_errors
from ouro_mcp.params import (
    ATTRIBUTION_DESC,
    ActionStatuses,
    Attribution,
    ExecutionMode,
    HttpMethod,
    JsonArray,
    JsonObject,
    RouteVisibility,
    ServiceAuthentication,
    ServiceVisibility,
)
from ouro_mcp.pricing import (
    MAX_BILLABLE_SECONDS_DESC,
    PRICE_CURRENCY_DESC,
    ROUTE_PRICING_DESC,
    UNIT_COST_DESC,
    UNIT_COST_SATS_DESC,
    UNIT_COST_USD_DESC,
    dual_price_fields,
    format_one_time_cost_summary,
    format_pay_per_use_cost_summary,
    per_use_pricing_kwargs,
)
from ouro_mcp.rendering import (
    clip,
    collapse_whitespace,
    dump_json,
    markdown_bullet,
    markdown_id,
    page_pagination,
    render_markdown_list,
    truncate_response,
)
from ouro_mcp.routes import (
    route_caller_parameters,
    route_input_assets_summary,
    route_output_assets_for_body,
    route_properties_for_body,
    route_request_body_without_input_assets,
    validate_route_body,
)
from ouro_mcp.uploads import resolve_local_path
from ouro_mcp.summaries import (
    format_asset_summary,
    short_description,
)
from ouro_mcp.utils import (
    as_dict,
    optional_kwargs,
    resolve_location,
)

log = logging.getLogger(__name__)

# MCP clients abort requests after 60 s by default, discarding the action_id a
# longer wait would have returned with the still-running action.
DEFAULT_WAIT_S = 45
# Each wait holds a server thread, and clients give up at 60 s anyway
MAX_WAIT_S = 55

FINAL_ACTION_STATUSES = {"success", "error", "timed-out", "cancelled"}


# Shown on `timed-out` actions: agents read the word as "probably done".
TIMED_OUT_NOTE = (
    "Ouro stopped waiting for this run after a long silence from the service. "
    "It did not succeed: no result or outputs were recorded and any charge "
    "was released. A late result will not be accepted; execute the route "
    "again if you still need it."
)


CANCELLED_NOTE = (
    "The run was cancelled on request. It is final but not a failure; outputs "
    "it had not reported are not recorded. A runtime-priced run is billed for "
    "the seconds up to the cancel; anything else is free."
)

CANCELLING_NOTE = (
    "A cancel was requested (`cancel_requested_at`) and the service is "
    "stopping the run; it will end as \"cancelled\". Don't cancel again."
)

# What each refused cancel means, in the agent's terms
CANCEL_REFUSALS = {
    "cancel_unsupported": (
        "This route can't cancel a run: it declares no cancel path, so the run "
        "continues until it finishes. Nothing was changed."
    ),
    "action_not_started": (
        "The run is still queued and hasn't reached its service yet. Try "
        "again in a few seconds."
    ),
    "action_finished": (
        "The run already finished, so there is nothing to cancel. Read its "
        "outcome with get_action."
    ),
}


def _pending_message(action_id: str, lead: str) -> str:
    return (
        f"{lead} The action is STILL RUNNING: it has not finished, succeeded, "
        "or failed, and there is no result yet. Do not execute the route "
        "again. Check on it with `get_action(id=<action_id>)` (wait=true blocks "
        "up to `timeout`). If you have a shell with ouro-py installed and "
        f"OURO_API_KEY set, run `ouro action wait {action_id}` as a background "
        "command instead: it exits when the action finishes, so you are told "
        "without polling."
    )


def _route_action_embed(route_id: str, action_id: str) -> str:
    return (
        "```assetComponent\n"
        + json.dumps(
            {
                "id": route_id,
                "assetType": "route",
                "viewMode": "preview",
                "displayConfig": {"actionId": action_id},
            }
        )
        + "\n```"
    )


def _route_action_link(action_id: str, label: str = "View run") -> str:
    return f"[{label}](action:{action_id})"


def _attach_action_markdown(
    result: dict[str, Any], route_id: str, action_id: str
) -> dict[str, Any]:
    result["embed_markdown"] = _route_action_embed(route_id, action_id)
    result["link_markdown"] = _route_action_link(action_id)
    return result


# A service's error text can carry log paths and a convergence table; the
# compact result keeps the start, the full text stays under include_response.
ERROR_MESSAGE_MAX_CHARS = 400


def _action_error_context(response: Any) -> dict[str, Any]:
    if not isinstance(response, dict):
        return {}
    error = response.get("error") if isinstance(response.get("error"), dict) else response
    status = (
        response.get("statusCode")
        or error.get("statusCode")
        or error.get("status")
        or error.get("upstreamStatus")
    )
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None
    # Services also report `{"error": "<text>", "error_code": "<slug>"}` (the
    # DFT routes do): without these fallbacks a failed run's compact result
    # said only "route_execution_failed" and the reason needed the full body.
    code = error.get("code") or error.get("error_code")
    message = error.get("message")
    if not isinstance(message, str) or not message.strip():
        message = next(
            (
                error.get(key)
                for key in ("error", "detail")
                if isinstance(error.get(key), str) and error.get(key).strip()
            ),
            None,
        )
    if isinstance(message, str) and len(message) > ERROR_MESSAGE_MAX_CHARS:
        message = message[: ERROR_MESSAGE_MAX_CHARS - 1].rstrip() + "…"
    retryable = error.get("retryable")
    if retryable is None and status is not None:
        retryable = status in {408, 429, 500, 502, 503, 504}
    error_type = error.get("type")
    is_external = error_type == "external_service_error" or (
        isinstance(code, str) and code.startswith("external_service")
    )
    result: dict[str, Any] = {
        "error_type": "external_service_error" if is_external else "route_execution_failed",
        "message": message,
        "retryable": retryable,
        "status_code": status,
        "code": code,
    }
    return {k: v for k, v in result.items() if v is not None}


_SUMMARIZED_ERROR_KEYS = {
    "code", "message", "retryable", "status", "statusCode", "type", "upstreamStatus",
}


def _error_details(response: Any) -> Any:
    """The raw error payload, or None when `_action_error_context` covers all of it."""
    if not isinstance(response, dict):
        return response
    error = response.get("error")
    if isinstance(error, dict):
        covered = set(error) <= _SUMMARIZED_ERROR_KEYS and set(response) <= (
            _SUMMARIZED_ERROR_KEYS | {"error"}
        )
    else:
        covered = set(response) <= _SUMMARIZED_ERROR_KEYS
    # A message the compact context had to shorten is not covered by it.
    source = error if isinstance(error, dict) else response
    message = source.get("message")
    if isinstance(message, str) and len(message) > ERROR_MESSAGE_MAX_CHARS:
        covered = False
    return None if covered else response


def _format_route_cost_preview(
    route: Any, currency: Optional[str] = None
) -> Optional[dict[str, Any]]:
    """Build a `cost_preview` block for an upcoming route execution.

    Returns None for free routes. For monetized routes, surfaces the
    structured cost fields plus a human-readable `cost_summary` so the agent
    can confirm what the user is about to be charged before invoking the
    route for real.
    """
    monetization = getattr(route, "monetization", None)
    if not monetization or monetization == "none":
        return None
    requested = currency
    currency = (getattr(route, "price_currency", None) or "usd").lower()
    preview: dict[str, Any] = {
        "monetization": monetization,
        "price_currency": currency,
        "warning": "This route will charge the caller when executed.",
    }
    if monetization == "pay-per-use":
        unit_cost = getattr(route, "unit_cost", None)
        cost_unit = getattr(route, "cost_unit", None) or "call"
        preview["unit_cost"] = unit_cost
        preview["cost_unit"] = cost_unit
        cost_accounting = getattr(route, "cost_accounting", None)
        max_billable_seconds = getattr(route, "max_billable_seconds", None)
        preview["cost_accounting"] = cost_accounting
        if cost_accounting == "runtime":
            preview["max_billable_seconds"] = max_billable_seconds
        if unit_cost is not None:
            preview["cost_summary"] = format_pay_per_use_cost_summary(
                unit_cost,
                cost_unit,
                currency,
                cost_accounting,
                max_billable_seconds,
            )
        # Sold in both currencies: show each price and which one this call pays
        dual = dual_price_fields(
            route, "unit_cost", cost_unit, cost_accounting, max_billable_seconds
        )
        if dual:
            preview.update(dual)
            preview["charge_currency"] = requested or currency
    else:
        price = getattr(route, "price", None)
        preview["price"] = price
        if price is not None:
            preview["cost_summary"] = format_one_time_cost_summary(price, currency)
    return preview


def _format_action_cost(
    usage_record: Any = None,
    btc_charges: Any = None,
    metadata: Any = None,
) -> Optional[dict[str, Any]]:
    """Build a `cost` block for an action.

    USD routes: data comes from the joined `usage_record` row. The cost is
    held on the caller's Ouro balance while the call runs ("reserved") and
    settled to the creator when it completes ("confirmed").

    BTC routes: data comes from the joined `transactions` rows (Spark wallet
    transfer settled atomically per call). RLS filters to the rows visible
    to the caller — usually one of `route_usage` (buyer) or `route_revenue`
    (creator).

    Free runs of paid routes (e.g. creator/org-owned routes): data comes from
    `metadata["waived_charge"]`, reporting what the run would have cost with
    `waived: True`.

    Returns None for free routes or when RLS hides every billing row from
    the caller. Always emits a human-readable `cost_summary` so agents that
    ignore the structured fields still see what the run cost (or earned).
    """
    ur = as_dict(usage_record)
    if ur:
        total_cents = ur.get("total_cents")
        status = ur.get("status")
        cost: dict[str, Any] = {
            "currency": "usd",
            "total_cents": total_cents,
            "unit_cost_cents": ur.get("unit_cost_cents"),
            "quantity": ur.get("quantity"),
            "cost_unit": ur.get("cost_unit"),
            "status": status,
        }
        if total_cents is not None:
            suffix = " held (in-progress)" if status == "reserved" else " charged"
            cost["cost_summary"] = f"${total_cents / 100:.2f}" + suffix
        return {k: v for k, v in cost.items() if v is not None}

    charges = btc_charges or []
    if not isinstance(charges, list):
        charges = [charges]
    charges = [as_dict(c) for c in charges if c is not None]
    if charges:
        # Prefer the buyer's route_usage row (the actual cost). Fall back to
        # route_revenue for creator viewers who can only see their own row via RLS.
        usage = next(
            (c for c in charges if c.get("type") == "route_usage"),
            None,
        )
        revenue = next(
            (c for c in charges if c.get("type") == "route_revenue"),
            None,
        )
        primary = usage or revenue
        if primary:
            raw_value = primary.get("value")
            sats = abs(int(raw_value)) if raw_value is not None else None
            cost = {
                "currency": "btc",
                "value_sats": sats,
                "status": primary.get("status"),
                "perspective": "buyer" if usage else "creator",
                "transfer_id": (primary.get("metadata") or {}).get("transfer_id"),
            }
            if sats is not None:
                suffix = " charged" if usage else " earned"
                cost["cost_summary"] = f"{sats:,} sats" + suffix
            return {k: v for k, v in cost.items() if v is not None}

    meta = as_dict(metadata)
    waived = as_dict(meta.get("waived_charge")) if meta else None
    if waived:
        currency = waived.get("currency")
        amount = waived.get("amount")
        cost = {
            "currency": currency,
            "quantity": waived.get("quantity"),
            "cost_unit": waived.get("cost_unit"),
            "runtime": waived.get("runtime"),
            "waived": True,
        }
        if currency == "usd" and amount is not None:
            cost["total_cents"] = amount
            cost["total_usd"] = round(amount / 100, 4)
            cost["cost_summary"] = f"${amount / 100:.2f} (waived)"
        elif currency == "btc" and amount is not None:
            sats = abs(int(amount))
            cost["value_sats"] = sats
            cost["cost_summary"] = f"{sats:,} sats (waived)"
        return {k: v for k, v in cost.items() if v is not None}

    return None


def _format_action_result(
    action: Any,
    *,
    route_id: Optional[str] = None,
    route_name: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    include_response: bool = True,
) -> dict[str, Any]:
    """Build the tool response dict for a completed (or errored) Action.

    `include_response` controls whether the full action `response` payload
    is inlined under `data` / `error`. Browse/poll paths (`get_action`)
    default to false; `execute_route` keeps the payload since it just ran.
    """
    # `status` is always the action's own status; `finished` says whether
    # there is a final outcome to act on yet.
    result: dict[str, Any] = {
        "status": action.status,
        "finished": action.status in FINAL_ACTION_STATUSES,
        "action_id": str(action.id),
    }
    cancel_requested_at = getattr(action, "cancel_requested_at", None)
    if cancel_requested_at:
        result["cancel_requested_at"] = _iso(cancel_requested_at)
    if action.status == "timed-out":
        result["note"] = TIMED_OUT_NOTE
    elif action.status == "cancelled":
        result["note"] = CANCELLED_NOTE
    elif cancel_requested_at and action.status not in FINAL_ACTION_STATUSES:
        result["cancelling"] = True
        result["note"] = CANCELLING_NOTE
    if route_id:
        result["route_id"] = route_id
        _attach_action_markdown(result, route_id, str(action.id))
    if route_name:
        result["route_name"] = route_name
    if duration_seconds is not None:
        result["duration_seconds"] = duration_seconds

    # For errored actions, always surface compact error context (message /
    # retryable / status_code). Full response bodies are opt-in via include_response.
    if action.is_error:
        result.update(_action_error_context(action.response))
        details = _error_details(action.response) if include_response else None
        if details is not None:
            result["error"] = _serialize_result(details)
    elif include_response:
        result["data"] = _serialize_result(action.response)

    for key in ("route_revision", "freshness"):
        if getattr(action, key, None):
            result[key] = str(getattr(action, key))
    # Surface inputs and outputs exclusively as the modern plural
    # `input_assets` / `output_assets` lists. Legacy actions with only the
    # singular `input_asset` / `output_asset` FK columns get synthesized
    # into a one-row list with `is_primary: True` so there's only one shape
    # for agents to learn.
    input_assets = _unified_action_assets(
        getattr(action, "input_assets", None),
        getattr(action, "input_asset", None),
    )
    if input_assets:
        result["input_assets"] = input_assets

    output_assets = _unified_action_assets(
        getattr(action, "output_assets", None),
        getattr(action, "output_asset", None),
    )
    if output_assets:
        result["output_assets"] = output_assets

    cost = _format_action_cost(
        usage_record=getattr(action, "usage_record", None),
        btc_charges=getattr(action, "btc_charges", None),
        metadata=getattr(action, "metadata", None),
    )
    if cost:
        result["cost"] = cost

    return result


def _asset_location(asset: dict[str, Any]) -> dict[str, Any]:
    """Where an asset lives, named the way get_asset's summary names it."""
    team = asset.get("team") if isinstance(asset.get("team"), dict) else {}
    organization = asset.get("organization") or team.get("organization")
    organization = organization if isinstance(organization, dict) else {}
    return {
        "org_id": asset.get("org_id") or organization.get("id"),
        "org_name": organization.get("name"),
        "team_id": asset.get("team_id") or team.get("id"),
        "team_name": team.get("name"),
        "visibility": asset.get("visibility"),
    }


def _compact_asset(asset: Any, *, location: bool = False) -> Optional[dict[str, Any]]:
    asset = as_dict(asset)
    if not asset:
        return None
    result = {
        "id": str(asset.get("id", "")),
        "name": asset.get("name"),
        "asset_type": asset.get("asset_type"),
        "version": asset.get("version"),
    }
    if location:
        result.update(
            {k: str(v) for k, v in _asset_location(asset).items() if v}
        )
    if asset.get("description"):
        result["description"] = short_description(asset.get("description"))
    return {k: v for k, v in result.items() if v not in (None, "")}


# team id -> organization id. A team never moves to another organization, so
# one read per team is enough; the run itself still checks access.
_TEAM_ORGS: dict[str, str] = {}
_TEAM_ORGS_MAX = 2048


def _team_org_id(ouro: Any, team_id: str) -> Optional[str]:
    """The organization a team belongs to, or None when it can't be read."""
    if team_id in _TEAM_ORGS:
        return _TEAM_ORGS[team_id]
    team = as_dict(ouro.teams.retrieve(team_id))
    org_id = team.get("org_id") or (team.get("organization") or {}).get("id")
    if not org_id:
        return None
    if len(_TEAM_ORGS) >= _TEAM_ORGS_MAX:
        _TEAM_ORGS.clear()
    _TEAM_ORGS[team_id] = str(org_id)
    return str(org_id)


def _compact_action_assets(rows: Any) -> Optional[list[dict[str, Any]]]:
    """Slim a list of action_assets rows for tool responses.

    Routes declare named input and output slots (e.g. a benchmarking route
    that produces `report` and `raw_results` files). The backend stores
    those in the `action_assets` join table, surfaced as `input_assets` /
    `output_assets` lists on the Action with the per-row shape::

        {"name": str, "is_primary": bool, "asset_id": uuid,
         "asset_type": str, "asset_version": int | None, "asset": {full asset record}}

    For the agent we only need the logical slot `name`, the optional
    `is_primary` marker, and a compact view of the resolved asset with
    where it lives: Ouro places a route's outputs, so the agent learns the
    organization and team from the result rather than choosing them.
    Returns `None` when the list is empty/missing so callers can omit the
    key entirely.
    """
    if not isinstance(rows, list) or not rows:
        return None
    out: list[dict[str, Any]] = []
    for row in rows:
        row = as_dict(row)
        if not row:
            continue
        entry: dict[str, Any] = {}
        name = row.get("name")
        if name:
            entry["name"] = name
        # The run's stamp can differ from the nested asset's live version.
        if row.get("asset_version") is not None:
            entry["asset_version"] = row["asset_version"]
        if row.get("freshness"):
            entry["freshness"] = row["freshness"]
        # Only emit `is_primary` when True — the default (False) is implicit
        # and would just be noise on the many non-primary entries.
        if row.get("is_primary"):
            entry["is_primary"] = True
        # Prefer the resolved nested `asset` join; fall back to the FK
        # columns when the join wasn't selected so the agent still gets
        # `{id, asset_type}` to follow up on.
        asset = _compact_asset(row.get("asset"), location=True)
        if asset is None and row.get("asset_id"):
            asset = _compact_asset(
                {
                    "id": row.get("asset_id"),
                    "asset_type": row.get("asset_type"),
                }
            )
        if asset:
            entry["asset"] = asset
        elif row.get("asset_type") and row.get("freshness") == "unavailable":
            entry["asset_type"] = row["asset_type"]
        if entry:
            out.append(entry)
    return out or None


def _unified_action_assets(
    plural_rows: Any,
    legacy_singular: Any,
) -> Optional[list[dict[str, Any]]]:
    """Return the slim plural list, synthesizing from the legacy singular when needed.

    The agent-facing tool response only carries the plural
    `input_assets` / `output_assets` shape — but the backend still keeps
    the pre-action_assets FK columns (`input_asset` / `output_asset`)
    populated for actions that predate the join table. To keep one shape
    for agents to learn, wrap that legacy single asset into a one-row
    plural list when no join rows exist. The synthesized entry has no
    `name` (legacy actions never had a logical slot name) and is marked
    `is_primary: True` so agents iterating the list can still find the
    canonical output.
    """
    plural = _compact_action_assets(plural_rows)
    if plural:
        return plural
    legacy = _compact_asset(legacy_singular, location=True)
    if legacy:
        return [{"is_primary": True, "asset": legacy}]
    return None


def format_action_summary(
    action: Any,
    *,
    include_response: bool = False,
) -> dict[str, Any]:
    action = as_dict(action)
    route_id = str(
        action.get("route_id") or (action.get("route") or {}).get("id") or ""
    )
    action_id = str(action.get("id", ""))
    result: dict[str, Any] = {
        "action_id": action_id,
        "action_status": action.get("status"),
        "route_id": route_id or None,
        "user_id": str(action.get("user_id", "")) if action.get("user_id") else None,
        "created_at": action.get("created_at"),
        "started_at": action.get("started_at"),
        "finished_at": action.get("finished_at"),
        "cancel_requested_at": action.get("cancel_requested_at"),
        "run_seconds": _run_seconds(action),
        "last_updated": action.get("last_updated"),
    }

    for key in ("route_revision", "freshness"):
        if action.get(key):
            result[key] = str(action[key])
    route = _compact_asset(action.get("route"))
    if route:
        result["route"] = route

    # Unified shape: only emit the plural `input_assets` / `output_assets`
    # lists. Legacy actions whose join rows haven't been backfilled fall
    # back to a synthesized one-row list from the FK columns so the agent
    # surface stays uniform. Per-row shape: `{name, is_primary?, asset:
    # {id, asset_type, name?, description?}}` — discriminate by `name`,
    # not by position.
    input_assets = _unified_action_assets(
        action.get("input_assets"), action.get("input_asset")
    )
    if input_assets:
        result["input_assets"] = input_assets

    output_assets = _unified_action_assets(
        action.get("output_assets"), action.get("output_asset")
    )
    if output_assets:
        result["output_assets"] = output_assets

    # The request body: list endpoints return it as `request`, full reads in metadata
    request = action.get("request")
    if request is None and isinstance(action.get("metadata"), dict):
        request = action["metadata"].get("body")
    if request:
        result["request"] = request
    if action.get("metadata"):
        result["metadata"] = action.get("metadata")
    if include_response and action.get("response") is not None:
        result["response"] = _serialize_result(action.get("response"))
    cost = _format_action_cost(
        usage_record=action.get("usage_record"),
        btc_charges=action.get("btc_charges"),
        metadata=action.get("metadata"),
    )
    if cost:
        result["cost"] = cost
    if route_id and action_id:
        _attach_action_markdown(result, route_id, action_id)

    return {k: v for k, v in result.items() if v is not None}


def _action_asset_refs(rows: Any) -> Optional[str]:
    """`name `id`, ...` for an action's input or output assets."""
    refs = []
    for row in rows or []:
        asset = row.get("asset") or {}
        if asset.get("id"):
            label = collapse_whitespace(asset.get("name") or asset.get("asset_type") or "asset")
            refs.append(f"{label} `{asset['id']}`")
    return ", ".join(refs) or None


# Enough of a run's request to tell runs of one route apart
REQUEST_SUMMARY_CHARS = 160


def _request_summary(request: Any) -> Optional[str]:
    """``key=value, ...`` for a run's request body, cut to one short line."""
    if not isinstance(request, dict) or not request:
        return None
    pairs = []
    for key, value in request.items():
        text = value if isinstance(value, str) else json.dumps(value, default=str, separators=(",", ":"))
        pairs.append(f"{key}={text}")
    return clip(collapse_whitespace(", ".join(pairs)), REQUEST_SUMMARY_CHARS)


def _run_seconds(action: dict[str, Any]) -> Optional[int]:
    try:
        started = datetime.fromisoformat(str(action["started_at"]).replace("Z", "+00:00"))
        finished = datetime.fromisoformat(str(action["finished_at"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    return max(0, round((finished - started).total_seconds()))


def _run_time_label(seconds: Any) -> Optional[str]:
    if not isinstance(seconds, int):
        return None
    return f"ran {seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"ran {seconds}s"


# How to cite a run, said once in a list header instead of once per row
ACTION_LINK_HINT = (
    "Link a run in Ouro markdown as [label](action:<id>); "
    "get_action returns the embed block."
)


def action_summary_line(summary: Any, *, show_route: bool = True) -> str:
    """Render one action summary dict as a markdown bullet.

    Inputs, outputs, run time and cost are on the line so an agent can tell
    runs apart without a `get_action` per row. The response (when the
    caller asked for it) goes in the body.
    """
    if not isinstance(summary, dict):
        summary = format_action_summary(summary)
    status_val = summary.get("action_status") or summary.get("status")
    if status_val in ("queued", "in-progress") and summary.get("cancel_requested_at"):
        status_val = f"{status_val} (cancelling)"
    route = summary.get("route") if isinstance(summary.get("route"), dict) else None
    cost = summary.get("cost") if isinstance(summary.get("cost"), dict) else None
    parts = [
        markdown_id(summary.get("action_id") or summary.get("id")),
        f"status: {status_val}" if status_val else None,
        f"route_id: `{summary['route_id']}`" if show_route and summary.get("route_id") else None,
        summary.get("created_at"),
        _run_time_label(summary.get("run_seconds")),
        (cost or {}).get("cost_summary"),
    ]
    body = []
    request = _request_summary(summary.get("request"))
    if request:
        body.append(f"with: {request}")
    inputs = _action_asset_refs(summary.get("input_assets"))
    if inputs:
        body.append(f"in: {inputs}")
    outputs = _action_asset_refs(summary.get("output_assets"))
    if outputs:
        body.append(f"out: {outputs}")
    if "response" in summary:
        response = json.dumps(summary["response"], default=str)
        body.append("response: " + clip(response, 600))
    name = (route or {}).get("name") or "action"
    return markdown_bullet(str(name), *parts, body=" · ".join(body) or None)


def _format_log_entry(log_entry: Any) -> dict[str, Any]:
    log_entry = as_dict(log_entry)
    result: dict[str, Any] = {
        "level": log_entry.get("level"),
        "event_type": log_entry.get("event_type"),
        "message": log_entry.get("message"),
        "origin": log_entry.get("origin"),
        "source": log_entry.get("source"),
        "created_at": log_entry.get("created_at"),
    }
    asset = _compact_asset(log_entry.get("asset"))
    if asset:
        result["asset"] = asset
    user = log_entry.get("user")
    if isinstance(user, dict):
        result["user"] = {
            "user_id": str(user.get("user_id", "")),
            "username": user.get("username"),
        }
    if log_entry.get("metadata"):
        result["metadata"] = log_entry.get("metadata")
    return {k: v for k, v in result.items() if v is not None}


def _fetch_action_logs(
    ouro: Any,
    action_id: str,
    *,
    level: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    sort_order: str = "asc",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load action logs. Returns `(log_rows, pagination)`."""
    if limit <= 0 or limit > 500:
        raise ValueError("limit must be between 1 and 500.")
    if offset < 0:
        raise ValueError("offset must be non-negative.")
    if sort_order not in {"asc", "desc"}:
        raise ValueError("sort_order must be 'asc' or 'desc'.")

    page = ouro.routes.get_action_logs(
        action_id,
        level=level,
        limit=limit,
        offset=offset,
        sort_order=sort_order,
    )
    return [_format_log_entry(item) for item in page], page_pagination(page)


_LICENSE_DESC = (
    'SPDX license id for services/routes: "MIT" | "Apache-2.0" | "GPL-3.0-only" | '
    '"AGPL-3.0-only" | "MPL-2.0" | "ARR". Defaults to MIT for new services.'
)
_OUTPUT_ASSETS_DESC = (
    "Keyed Ouro asset outputs, e.g. "
    '{"structure": {"asset_type": "file", "primary": true, "role": "variant"}, '
    '"phases_dataset": {"asset_type": "dataset", "when": {"include_dataset": true}}}. '
    "`when` names request body fields that switch an output on (all must match; "
    "a list matches any value; a field the caller omits takes its schema default); "
    "`optional: true` means a run may not produce it; `embedded_in` names the post "
    "output it goes into while that post is created. `role` says what the output is to "
    'the run\'s input: "variant" (the same thing, improved, e.g. a relaxed CIF), '
    '"result" (computed about it, e.g. phonons; the default with an input), '
    '"supporting" (intermediate or raw, e.g. a trajectory) or "new" (standalone). '
    '"version" is accepted as an older name for "variant". '
    "Lists fold variants, results and supporting assets under their source."
)


def _upload_local_file_inputs(ouro: Any, input_assets: Any) -> Any:
    """Upload `{"file_path": ...}` inputs as scratch uploads for this run."""
    if not isinstance(input_assets, dict):
        return input_assets
    resolved: dict[str, Any] = {}
    for name, value in input_assets.items():
        if isinstance(value, dict) and value.get("file_path"):
            path = resolve_local_path(str(value["file_path"]))
            resolved[name] = ouro.files.upload_input(
                path, file_name=value.get("file_name") or path.name
            )
        else:
            resolved[name] = value
    return resolved


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations={"idempotentHint": False})
    @handle_ouro_errors
    def create_service(
        name: Annotated[str, Field(description="Service name")],
        base_url: Annotated[
            str,
            Field(description="Base URL of the upstream API, e.g. 'https://api.example.com'"),
        ],
        ctx: Context,
        org_id: Annotated[
            Optional[str],
            Field(description="Organization UUID. Omit when the server is pinned to an organization"),
        ] = None,
        team_id: Annotated[
            Optional[str],
            Field(description="Team UUID. Omit to use the pinned organization's default team"),
        ] = None,
        authentication: Annotated[
            ServiceAuthentication, Field(description="How Ouro authenticates to the upstream API")
        ] = "None",
        spec_url: Annotated[
            Optional[str],
            Field(
                description=(
                    "URL to an OpenAPI (Swagger) spec. When provided, the "
                    "service's routes are parsed and created automatically."
                )
            ),
        ] = None,
        spec_path: Annotated[
            Optional[str],
            Field(description="Storage path to an already-uploaded OpenAPI spec file."),
        ] = None,
        spec_upload_id: Annotated[
            Optional[str],
            Field(
                description="upload_id from create_upload_url for a local OpenAPI spec file (.json or .yaml)"
            ),
        ] = None,
        visibility: Annotated[
            Optional[ServiceVisibility],
            Field(description="Omit to follow the team: public in a public team, organization in an internal one"),
        ] = None,
        description: Annotated[
            Optional[str], Field(description="Short description of the service")
        ] = None,
        version: Annotated[Optional[str], Field(description="Optional version string")] = None,
        auth_url: Annotated[
            Optional[str],
            Field(description="OAuth authorization URL (only for 'OAuth 2.0' auth)"),
        ] = None,
        license_id: Annotated[str, Field(description=_LICENSE_DESC)] = "MIT",
        attribution: Annotated[Optional[Attribution], Field(description=ATTRIBUTION_DESC)] = None,
    ) -> str:
        """Publish an external API as a service on Ouro.

        `base_url` must be unique across Ouro. Pass `spec_url`, or
        `spec_upload_id` for a spec file on your machine (upload it with
        create_upload_url first), to register from an OpenAPI spec — routes
        are parsed and created automatically. `spec_path` names a spec already
        in Ouro's spec storage. Omit all three to create a service with no
        routes yet, then add routes from the web UI.

        Set `license_id` and `attribution` when wrapping third-party models.
        """
        ouro = ctx.request_context.lifespan_context.ouro
        org_id, team_id = resolve_location(ouro, org_id, team_id)
        service = ouro.services.create(
            name=name,
            base_url=base_url,
            authentication=authentication,
            visibility=visibility,
            description=description,
            org_id=org_id,
            team_id=team_id,
            license_id=license_id,
            attribution=attribution,
            **optional_kwargs(
                spec_url=spec_url,
                spec_path=spec_path,
                spec_upload_id=spec_upload_id,
                version=version,
                auth_url=auth_url,
            ),
        )

        return dump_json(format_asset_summary(service))

    @mcp.tool(annotations={"idempotentHint": True})
    @handle_ouro_errors
    def update_service(
        id: Annotated[str, Field(description="Service UUID")],
        ctx: Context,
        name: Annotated[Optional[str], Field(description="New name")] = None,
        base_url: Annotated[
            Optional[str], Field(description="New upstream base URL (must be unique)")
        ] = None,
        authentication: Annotated[
            Optional[ServiceAuthentication],
            Field(description="How Ouro authenticates to the upstream API"),
        ] = None,
        spec_url: Annotated[
            Optional[str],
            Field(description="URL to an OpenAPI spec; re-parses and syncs the service's routes."),
        ] = None,
        spec_path: Annotated[
            Optional[str],
            Field(description="Storage path to an uploaded OpenAPI spec; re-parses routes."),
        ] = None,
        spec_upload_id: Annotated[
            Optional[str],
            Field(
                description="upload_id from create_upload_url for a local OpenAPI spec file; re-parses routes."
            ),
        ] = None,
        refresh_spec: Annotated[
            bool,
            Field(
                description=(
                    "Re-fetch the service's stored remote OpenAPI spec URL and "
                    "sync its routes. No spec_url needs to be provided."
                )
            ),
        ] = False,
        visibility: Annotated[Optional[ServiceVisibility], Field(description="New visibility")] = None,
        description: Annotated[Optional[str], Field(description="New description")] = None,
        version: Annotated[Optional[str], Field(description="New version string")] = None,
        auth_url: Annotated[Optional[str], Field(description="OAuth authorization URL")] = None,
        org_id: Annotated[Optional[str], Field(description="Move to organization UUID")] = None,
        team_id: Annotated[Optional[str], Field(description="Move to team UUID")] = None,
        license_id: Annotated[
            Optional[str], Field(description=_LICENSE_DESC)
        ] = None,
        attribution: Annotated[Optional[Attribution], Field(description=ATTRIBUTION_DESC)] = None,
    ) -> str:
        """Update a service's metadata (name, base_url, auth, visibility, ...).

        Service config merges into `metadata`; provenance merges into
        `attribution`. Pass only what changes. Providing `spec_url`,
        `spec_upload_id` or `spec_path` re-parses the OpenAPI spec and syncs routes. Set
        `refresh_spec=true` to re-fetch the stored remote spec URL.
        """
        ouro = ctx.request_context.lifespan_context.ouro
        if refresh_spec and spec_url is None and spec_path is None and spec_upload_id is None:
            current = ouro.services.retrieve(id)
            spec_url = current.metadata.spec_url if current.metadata else None
            if not spec_url:
                raise ValueError(
                    "refresh_spec=true requires the service to have a stored spec_url"
                )

        service = ouro.services.update(
            id,
            **optional_kwargs(
                name=name,
                base_url=base_url,
                authentication=authentication,
                spec_url=spec_url,
                spec_path=spec_path,
                spec_upload_id=spec_upload_id,
                visibility=visibility,
                description=description,
                version=version,
                auth_url=auth_url,
                org_id=org_id,
                team_id=team_id,
                license_id=license_id,
                attribution=attribution,
            ),
        )

        return dump_json(format_asset_summary(service))

    @mcp.tool(annotations={"idempotentHint": False})
    @handle_ouro_errors
    def create_route(
        service_id: Annotated[str, Field(description="UUID of the service to add the route to")],
        method: Annotated[HttpMethod, Field(description="HTTP method")],
        path: Annotated[str, Field(description="Route path on the upstream API, e.g. '/predict'")],
        ctx: Context,
        name: Annotated[
            Optional[str],
            Field(description="Display name; defaults to '{method} {path}' when omitted"),
        ] = None,
        description: Annotated[Optional[str], Field(description="Route description")] = None,
        visibility: Annotated[
            Optional[RouteVisibility], Field(description="Defaults to the service's (\"inherit\")")
        ] = None,
        unit_cost: Annotated[Optional[float], Field(description=UNIT_COST_DESC)] = None,
        price_currency: Annotated[
            Optional[Literal["usd", "btc"]], Field(description=PRICE_CURRENCY_DESC)
        ] = None,
        unit_cost_usd: Annotated[
            Optional[float], Field(description=UNIT_COST_USD_DESC)
        ] = None,
        unit_cost_sats: Annotated[
            Optional[float], Field(description=UNIT_COST_SATS_DESC)
        ] = None,
        cost_unit: Annotated[
            Optional[str], Field(description='What one charge covers; defaults to "call"')
        ] = None,
        pricing: Annotated[
            Optional[Literal["per_call", "per_second"]],
            Field(description=ROUTE_PRICING_DESC),
        ] = None,
        max_billable_seconds: Annotated[
            Optional[int], Field(description=MAX_BILLABLE_SECONDS_DESC)
        ] = None,
        parameters: Annotated[Optional[JsonArray], Field(description="OpenAPI-style parameters")] = None,
        request_body: Annotated[Optional[JsonObject], Field(description="Request body schema")] = None,
        input_assets: Annotated[
            Optional[JsonObject],
            Field(description='Keyed Ouro asset inputs, e.g. {"structure": {"asset_type": "file"}}'),
        ] = None,
        output_assets: Annotated[Optional[JsonObject], Field(description=_OUTPUT_ASSETS_DESC)] = None,
        execution_mode: Annotated[
            ExecutionMode, Field(description='"async" for long-running upstreams')
        ] = "sync",
        license_id: Annotated[Optional[str], Field(description=_LICENSE_DESC)] = None,
        attribution: Annotated[Optional[Attribution], Field(description=ATTRIBUTION_DESC)] = None,
    ) -> str:
        """Add a route (a single API endpoint) to a service.

        `method` + `path` must be unique within the service. Use this after
        `create_service` to expose individual endpoints, or when a service was
        created without an OpenAPI spec. `org_id`, `team_id`, and `visibility`
        default to the parent service's values.

        To charge per call, set visibility="monetized" with unit_cost and
        price_currency. To charge per second of runtime (long jobs of unknown
        length), also pass pricing="per_second" and max_billable_seconds.
        To sell in both currencies, give unit_cost_usd and unit_cost_sats
        instead of unit_cost; callers pick which to pay in, and price_currency
        is what's charged when they don't.

        Charts drawn on each run (`x-ouro-response-charts`) and the asset
        properties each run records (`x-ouro-properties`) can't be set here:
        they come only from the service's OpenAPI spec, so declare them there
        and re-sync with update_service(spec_url=...).
        """
        ouro = ctx.request_context.lifespan_context.ouro

        route = ouro.routes.create(
            service_id,
            method=method,
            path=path,
            execution_mode=execution_mode,
            **optional_kwargs(
                name=name,
                description=description,
                visibility=visibility,
                parameters=parameters,
                request_body=request_body,
                input_assets=input_assets,
                output_assets=output_assets,
                license_id=license_id,
                attribution=attribution,
            ),
            **per_use_pricing_kwargs(
                visibility,
                unit_cost,
                price_currency,
                cost_unit,
                pricing,
                max_billable_seconds,
                unit_cost_usd=unit_cost_usd,
                unit_cost_sats=unit_cost_sats,
            ),
        )

        return dump_json(format_asset_summary(route))

    @mcp.tool(annotations={"idempotentHint": True})
    @handle_ouro_errors
    def update_route(
        id: Annotated[str, Field(description='Route UUID, "entity/name" or the route\'s URL')],
        ctx: Context,
        method: Annotated[Optional[HttpMethod], Field(description="New HTTP method")] = None,
        path: Annotated[Optional[str], Field(description="New route path")] = None,
        name: Annotated[Optional[str], Field(description="New display name")] = None,
        description: Annotated[Optional[str], Field(description="New description")] = None,
        visibility: Annotated[
            Optional[RouteVisibility], Field(description='"inherit" follows the service')
        ] = None,
        unit_cost: Annotated[Optional[float], Field(description=UNIT_COST_DESC)] = None,
        price_currency: Annotated[
            Optional[Literal["usd", "btc"]], Field(description=PRICE_CURRENCY_DESC)
        ] = None,
        unit_cost_usd: Annotated[
            Optional[float], Field(description=UNIT_COST_USD_DESC)
        ] = None,
        unit_cost_sats: Annotated[
            Optional[float], Field(description=UNIT_COST_SATS_DESC)
        ] = None,
        cost_unit: Annotated[
            Optional[str], Field(description='What one charge covers; defaults to "call"')
        ] = None,
        pricing: Annotated[
            Optional[Literal["per_call", "per_second"]],
            Field(description=ROUTE_PRICING_DESC),
        ] = None,
        max_billable_seconds: Annotated[
            Optional[int], Field(description=MAX_BILLABLE_SECONDS_DESC)
        ] = None,
        parameters: Annotated[Optional[JsonArray], Field(description="OpenAPI-style parameters")] = None,
        request_body: Annotated[Optional[JsonObject], Field(description="Request body schema")] = None,
        input_assets: Annotated[Optional[JsonObject], Field(description="Keyed Ouro asset inputs")] = None,
        output_assets: Annotated[Optional[JsonObject], Field(description=_OUTPUT_ASSETS_DESC)] = None,
        execution_mode: Annotated[Optional[ExecutionMode], Field(description="Sync or async upstream")] = None,
        license_id: Annotated[Optional[str], Field(description=_LICENSE_DESC)] = None,
        attribution: Annotated[Optional[Attribution], Field(description=ATTRIBUTION_DESC)] = None,
    ) -> str:
        """Update a route's method, path, schema, or metadata.

        Only the fields you pass are changed; the route's name is preserved
        when `name` is omitted. Response charts come only from the service's
        OpenAPI spec (see create_route).
        """
        ouro = ctx.request_context.lifespan_context.ouro

        route = ouro.routes.update(
            id,
            **optional_kwargs(
                method=method,
                path=path,
                name=name,
                description=description,
                visibility=visibility,
                execution_mode=execution_mode,
                parameters=parameters,
                request_body=request_body,
                input_assets=input_assets,
                output_assets=output_assets,
                license_id=license_id,
                attribution=attribution,
            ),
            **per_use_pricing_kwargs(
                visibility,
                unit_cost,
                price_currency,
                cost_unit,
                pricing,
                max_billable_seconds,
                # Re-sending visibility keeps the route's pricing model
                default_pricing=None,
                unit_cost_usd=unit_cost_usd,
                unit_cost_sats=unit_cost_sats,
            ),
        )

        return dump_json(format_asset_summary(route))

    @mcp.tool(
        annotations={"destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
    )
    @handle_ouro_errors
    def execute_route(
        route_id: Annotated[
            str,
            Field(description='Route UUID, "entity/name" or the route\'s URL'),
        ],
        ctx: Context,
        body: Annotated[Optional[JsonObject], Field(description='Request body, e.g. {"key": "value"}')] = None,
        query: Annotated[Optional[JsonObject], Field(description='Query parameters, e.g. {"page": 1}')] = None,
        params: Annotated[Optional[JsonObject], Field(description='Path parameters, e.g. {"id": "abc"}')] = None,
        input_assets: Annotated[
            Optional[JsonObject],
            Field(
                description=(
                    'Keyed route inputs. Each is an asset id, e.g. {"structure": "<file id>"}, '
                    "or a file that should not become an asset (see below)"
                )
            ),
        ] = None,
        currency: Annotated[
            Optional[Literal["usd", "btc"]],
            Field(
                description=(
                    "Currency to pay in on a paid route sold in both (see "
                    "`currencies` on the route). Omit to pay in the route's "
                    "price_currency. A currency the route isn't sold in is "
                    "refused, never swapped for the other."
                )
            ),
        ] = None,
        notify: Annotated[
            Optional[Literal["all", "failure", "none"]],
            Field(
                description=(
                    "Which Ouro in-app notifications this run sends its owner "
                    'when it finishes: "all" (default), "failure" (only on '
                    'error or timeout), or "none". Use "none" or "failure" '
                    "when running many routes as steps of one workflow that "
                    "you will report on yourself."
                )
            ),
        ] = None,
        org_id: Annotated[
            Optional[str],
            Field(
                description=(
                    "Organization UUID to run this call in. The organization a "
                    "route runs in pays for it (when it sponsors its members' "
                    "usage) and owns what it creates. Omit to run in the pinned "
                    "organization, or in the user's personal context when not "
                    "pinned: they pay, and outputs are their personal work."
                )
            ),
        ] = None,
        team_id: Annotated[
            Optional[str],
            Field(
                description=(
                    "Team UUID for the assets this route creates. Must be in the "
                    "organization the route runs in. Omit to put them beside the "
                    "input asset when it is in that organization, else in the "
                    "organization's default team."
                )
            ),
        ] = None,
        dry_run: Annotated[
            bool,
            Field(description="Validate parameters without executing"),
        ] = False,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "If true (default), block until the action reaches a terminal "
                    "state. If false, return the action_id immediately so you can "
                    "check back later via get_action(id=<action_id>). Pass false for "
                    "long-running async routes you don't want to block on."
                )
            ),
        ] = True,
        timeout: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_WAIT_S,
                description=(
                    "Max seconds to wait for the route to complete before returning "
                    "the still-running action (finished=false) with its action_id. "
                    "Keep it under your client's request timeout (usually 60 s). "
                    "Ignored when wait=false."
                )
            ),
        ] = DEFAULT_WAIT_S,
    ) -> str:
        """Execute a platform route on Ouro. Use get_asset(route_id) first to see the route's execution schema.

        Billing: monetized routes WILL charge the caller per call. Check the
        route's `monetization` and `cost_summary` fields (via get_asset) before
        executing on a user's behalf, or use `dry_run=true` to get a
        `cost_preview` block in the response. Once the route runs, the
        returned `cost` block reports the actual charge.
        A route sold in both USD and sats lists `currencies` (primary first);
        pass `currency` to choose which wallet pays.

        Returns the completed action — data on success, error details on
        failure — plus `status`, `action_id`, and a `cost` block for
        monetized pay-per-use routes. Resolved inputs and produced assets
        come back as `input_assets` / `output_assets`: lists of
        `{name, is_primary?, asset: {id, asset_type, name?, description?,
        org_name?, team_name?, visibility?}}` entries, one per named slot
        the route declared. Discriminate by
        `name` (the slot name from the route's input/output schema), not
        by position; `is_primary: true` marks the canonical entry for
        legacy single-output routes.

        Always read `finished` before acting on the result. If the route
        doesn't complete within `timeout`, the response has `finished: false`
        with `status` "queued" or "in-progress" and the `action_id`: this
        tool stopped waiting, the run did not stop. It has no result yet, so
        call `get_action(id=<action_id>)` later rather than assuming an outcome or
        executing again (`list_my_actions` finds it if you lose the id).
        `status: "timed-out"` is different: a final failure where Ouro gave
        up on a run that went silent. `status: "cancelled"` is final too, and
        not a failure: the run was stopped with `cancel_action`. Embed the route with
        `displayConfig.actionId` to render the action inline in Ouro
        markdown.

        Async routes: routes whose `execution_mode == "async"` (or those with a
        large `p95_completion_ms`) typically take a long time. For those, pass
        `wait=false` to get the `action_id` back immediately and check on it
        later via `get_action(id=<action_id>)` rather than blocking the agent loop.

        Outputs can depend on the request: a declared output with
        `when: {"include_dataset": true}` is only created when the body
        matches. `dry_run=true` returns `expected_output_assets` with
        `will_create` resolved against the body you pass (`embedded: true`
        when an output goes into a post the run also creates), and
        `expected_properties` with `will_record` for the asset properties
        the run would record.

        For asset inputs, pass IDs with `input_assets` keyed by route body parameter
        name. Do not construct file/dataset/post body objects by hand; Ouro resolves
        those IDs into the service-facing request body.

        File inputs without assets: for screening runs and other inputs that
        would only be noise on Ouro, pass `{"upload_id": "<id>"}` from
        `create_upload_url(purpose="input")`.
        Or pass `{"file_path": "<path>"}` and the local file is uploaded for you.
        The file reaches the route like a file asset but never becomes one;
        scratch uploads are deleted after 7 days. Routes priced by their
        input, and inputs that take an asset id string, still need an asset.

        Where it runs: a route runs in one organization, or in the user's
        personal context. That context pays and keeps the outputs, so personal
        and organization work never mix. Pass `org_id` when the user is working
        in an organization; `team_id` picks the team inside it (a team outside
        it is refused). Each output asset reports the `org_name` and
        `team_name` it landed in: tell the user where their work went.
        """
        ouro = ctx.request_context.lifespan_context.ouro

        # A team names its organization, so the team alone is enough
        if team_id and not org_id and not getattr(ouro, "organization", None):
            org_id = _team_org_id(ouro, team_id)

        route = ouro.routes.retrieve(route_id)
        execution_mode = (
            getattr(route.route, "execution_mode", None) if route.route else None
        ) or "sync"
        metrics = getattr(route, "metrics", None)
        p95_completion_ms = (
            getattr(metrics, "p95_completion_ms", None) if metrics else None
        )
        avg_completion_ms = (
            getattr(metrics, "avg_completion_ms", None) if metrics else None
        )

        body_dict, query_dict, params_dict, input_assets_dict = body, query, params, input_assets
        body_errors = validate_route_body(route.route, body_dict) if route.route else []

        if dry_run:
            dry_run_payload: dict[str, Any] = {
                "dry_run": True,
                "route_id": str(route.id),
                "name": route.name,
                "execution_mode": execution_mode,
                "p95_completion_ms": p95_completion_ms,
                "avg_completion_ms": avg_completion_ms,
                "expected_parameters": route_caller_parameters(route.route.parameters) if route.route else None,
                "expected_request_body": (
                    route_request_body_without_input_assets(route.route)
                    if route.route
                    else None
                ),
                "expected_input_assets": (
                    route_input_assets_summary(route.route) if route.route else None
                ),
                "expected_output_assets": (
                    route_output_assets_for_body(route.route, body_dict)
                    if route.route
                    else None
                ),
                "expected_properties": (
                    route_properties_for_body(route.route, body_dict)
                    if route.route
                    else None
                ),
            }
            if body_errors:
                dry_run_payload["validation_errors"] = body_errors
            cost_preview = _format_route_cost_preview(route, currency)
            if cost_preview:
                dry_run_payload["cost_preview"] = cost_preview
            return dump_json(dry_run_payload)

        if body_errors:
            raise ValueError(
                f"Invalid request body for route {route.name or route.id}: "
                + " ".join(body_errors)
            )

        input_assets_dict = _upload_local_file_inputs(ouro, input_assets_dict)
        start = time.time()

        # Always take the action handle first, then wait on it from here. A
        # request held open until the route finishes outlives the client's
        # timeout on slow routes, and the action id is lost with it while the
        # run carries on (and bills).
        action = ouro.routes.execute(
            route,
            body=body_dict,
            query=query_dict,
            params=params_dict,
            input_assets=input_assets_dict,
            wait=False,
            **optional_kwargs(
                currency=currency, notify=notify, org_id=org_id, team_id=team_id
            ),
        )
        timed_out = False
        polled = False
        if wait and action.is_pending:
            try:
                action = ouro.routes.poll_action(
                    str(action.id),
                    poll_interval=5.0,
                    timeout=float(timeout),
                    raise_on_error=False,
                )
                polled = True
            except TimeoutError:
                timed_out = True

        duration = round(time.time() - start, 2)

        # Still running: return the action_id so the agent can come back for it.
        if action.is_pending:
            result = {
                "status": action.status,
                "finished": False,
                "action_id": str(action.id),
                "route_id": str(route.id),
                "route_name": route.name,
                "execution_mode": execution_mode,
                "p95_completion_ms": p95_completion_ms,
                "cancellable": bool(
                    route.route and getattr(route.route, "cancel_path", None)
                ),
                "message": _pending_message(
                    str(action.id),
                    f"Stopped waiting after {timeout}s."
                    if timed_out
                    else "Route accepted.",
                ),
            }
            _attach_action_markdown(result, str(route.id), str(action.id))
            return dump_json(result)

        # The execution envelope can contain a freshly synthesized action
        # before joined fields like `usage_record` are reloaded. Refresh once so
        # monetized route calls can include the same cost block as get_action().
        # A polled action was just read in full, so it needs no refresh.
        if not polled:
            try:
                action = ouro.routes.retrieve_action(str(action.id))
            except Exception:
                log.debug(
                    "Failed to refresh action %s after route execution",
                    getattr(action, "id", None),
                    exc_info=True,
                )

        result = _format_action_result(
            action,
            route_id=str(route.id),
            route_name=route.name,
            duration_seconds=duration,
        )
        result["execution_mode"] = execution_mode
        if p95_completion_ms is not None:
            result["p95_completion_ms"] = p95_completion_ms
        return dump_json(result)

    @mcp.tool(
        annotations={"readOnlyHint": True},
    )
    @handle_ouro_errors
    def get_action(
        id: Annotated[str, Field(description="Action UUID (the action_id execute_route returned)")],
        ctx: Context,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "If true, poll until the action completes "
                    "(up to `timeout` seconds) before returning."
                )
            ),
        ] = False,
        timeout: Annotated[
            int,
            Field(
                ge=1,
                le=MAX_WAIT_S,
                description=(
                    "Max seconds to wait when `wait=true`. Keep it under your "
                    "client's request timeout (usually 60 s)."
                )
            ),
        ] = DEFAULT_WAIT_S,
        include_logs: Annotated[
            bool,
            Field(description="Include recent action logs in the result"),
        ] = False,
        log_limit: Annotated[
            int, Field(ge=1, le=500, description="Max logs to include when include_logs=true")
        ] = 50,
        include_response: Annotated[
            bool,
            Field(
                description=(
                    "Include the action response payload under `data`/`error`. "
                    "Leave false for compact status + output asset ids; set true "
                    "when you need the full result body."
                )
            ),
        ] = False,
    ) -> str:
        """Check the status of a route action (execute_route result).

        Use this after `execute_route` returns `finished: false`, or to
        inspect a past action you want to reference / embed. Set `wait=true`
        to block until the action reaches a terminal state.

        `finished` tells you whether there is an outcome yet. While it is
        false (`status` "queued" or "in-progress") the run is still going,
        even if a wait just ran out: call again later. An in-progress run
        with `cancel_requested_at` (`cancelling: true`) is being stopped.
        `status` is final at "success", "error", "timed-out" (Ouro gave up on
        a silent run; nothing was recorded or charged), or "cancelled"
        (stopped on request; not a failure).

        By default returns status, route/action ids, compact input/output
        assets, embed_markdown, link_markdown, and cost — not the full response
        body. Pass `include_response=true` when you need `data`/`error` payloads.
        """
        ouro = ctx.request_context.lifespan_context.ouro
        action_id = id

        if wait:
            try:
                action = ouro.routes.poll_action(
                    action_id,
                    poll_interval=5.0,
                    timeout=float(timeout),
                    raise_on_error=False,
                )
            except TimeoutError:
                # Fall through to a snapshot read so the caller at least sees
                # current status + logs context.
                action = ouro.routes.retrieve_action(action_id)
                snapshot = _format_action_result(
                    action,
                    route_id=str(action.route_id) if action.route_id else None,
                    include_response=include_response,
                )
                snapshot["message"] = _pending_message(
                    action_id, f"Stopped waiting after {timeout}s."
                )
                if include_logs:
                    logs, _ = _fetch_action_logs(ouro, action_id, limit=log_limit)
                    snapshot["logs"] = logs
                return dump_json(snapshot)
        else:
            action = ouro.routes.retrieve_action(action_id)

        result = _format_action_result(
            action,
            route_id=str(action.route_id) if action.route_id else None,
            include_response=include_response,
        )
        if include_logs:
            logs, _ = _fetch_action_logs(ouro, action_id, limit=log_limit)
            result["logs"] = logs
        return dump_json(result)

    @mcp.tool(annotations={"destructiveHint": True, "idempotentHint": True})
    @handle_ouro_errors
    def cancel_action(
        action_id: Annotated[str, Field(description="Action UUID of a run you started")],
        ctx: Context,
    ) -> str:
        """Cancel a route run you started that is still in progress.

        Works only on routes that support it (`cancellable: true` from
        execute_route, `cancel_path` on the route). Returns `status`
        "cancelling" while the service stops the run, or "cancelled" when it
        ended on the spot; follow it with `get_action(id=<action_id>,
        wait=true)` until `status` is "cancelled". A runtime-priced run is
        billed for the seconds it ran up to the cancel; anything else is free.
        A refusal comes back with `error` "cancel_unsupported",
        "action_not_started" (still queued; retry shortly) or
        "action_finished".
        """
        ouro = ctx.request_context.lifespan_context.ouro
        try:
            outcome = ouro.routes.cancel_action(action_id)
        except ConflictError as e:
            reason = CANCEL_REFUSALS.get(e.code or "")
            if not reason:
                raise
            return dump_json(
                {
                    "error": e.code,
                    "message": reason,
                    "action_id": action_id,
                    "retryable": e.code == "action_not_started",
                }
            )
        result: dict[str, Any] = {
            "action_id": str(outcome.action_id),
            "status": outcome.status,
            "cancel_requested_at": _iso(outcome.cancel_requested_at),
        }
        if outcome.status == "cancelled":
            result["note"] = CANCELLED_NOTE
        else:
            result["signal_delivered"] = outcome.signal_delivered
            result["note"] = (
                "The service is stopping the run. Call get_action(id=<action_id>, "
                "wait=true) until status is \"cancelled\"."
                if outcome.signal_delivered
                else "The service didn't confirm the signal; Ouro will finish "
                "the run as cancelled itself within a few minutes."
            )
        return dump_json({k: v for k, v in result.items() if v is not None})

    @mcp.tool(
        annotations={"readOnlyHint": True},
    )
    @handle_ouro_errors
    def list_route_actions(
        route_id: Annotated[
            str,
            Field(description="Route UUID whose executions/actions should be listed"),
        ],
        ctx: Context,
        include_other_users: Annotated[
            bool,
            Field(
                description=(
                    "If false, list only your actions. If true, include visible actions "
                    "from all users."
                )
            ),
        ] = False,
        limit: Annotated[int, Field(ge=1, le=200, description="Max actions to return")] = 20,
        offset: Annotated[int, Field(ge=0, description="Pagination offset")] = 0,
        status: Annotated[
            Optional[ActionStatuses], Field(description='Statuses to keep, e.g. ["queued", "in-progress"]')
        ] = None,
        include_response: Annotated[
            bool,
            Field(description="Include each action response payload. Leave false for compact browsing."),
        ] = False,
    ) -> str:
        """List previous executions for a route, newest first.

        Use this when you need to find prior runs to reference or embed. Each
        row shows the run's input and output assets, run time and cost.
        """

        ouro = ctx.request_context.lifespan_context.ouro
        route = ouro.routes.retrieve(route_id)
        page = ouro.routes.list_actions(
            route,
            include_other_users=include_other_users,
            limit=limit,
            offset=offset,
            **optional_kwargs(status=status or None),
        )
        actions = list(page)

        results = [
            format_action_summary(action, include_response=include_response)
            for action in actions
        ]

        return truncate_response(
            render_markdown_list(
                results,
                line_fn=lambda row: action_summary_line(row, show_route=False),
                pagination=page_pagination(page),
                offset=offset,
                noun="route actions",
                empty_text="No route actions.",
                extras=[f"route: {route.name} — route_id: `{route.id}`", ACTION_LINK_HINT],
            )
        )

    @mcp.tool(
        annotations={"readOnlyHint": True},
    )
    @handle_ouro_errors
    def list_my_actions(
        ctx: Context,
        status: Annotated[
            Optional[ActionStatuses],
            Field(description='Statuses to keep; ["queued", "in-progress"] for everything still running'),
        ] = None,
        since: Annotated[
            Optional[str],
            Field(description="Only actions created at or after this ISO 8601 time"),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max actions to return")] = 20,
        offset: Annotated[int, Field(ge=0, description="Pagination offset")] = 0,
    ) -> str:
        """List your own route actions across every route, newest first.

        Use this to find runs you started earlier — including ones still
        running — when you no longer have the action_id or don't know which
        route they were on. Follow up with `get_action(id=<action_id>)` for
        outputs and cost.
        """
        statuses = status or []

        ouro = ctx.request_context.lifespan_context.ouro
        page = ouro.routes.list_my_actions(
            status=statuses or None, since=since, limit=limit, offset=offset
        )

        return truncate_response(
            render_markdown_list(
                [format_action_summary(action) for action in page],
                line_fn=action_summary_line,
                pagination=page_pagination(page),
                offset=offset,
                noun="actions",
                empty_text="No actions.",
                extras=[f"status: {', '.join(statuses)}"] if statuses else None,
            )
        )

    @mcp.tool(
        annotations={"readOnlyHint": True},
    )
    @handle_ouro_errors
    def get_action_logs(
        action_id: Annotated[str, Field(description="Action UUID")],
        ctx: Context,
        level: Annotated[
            Optional[Literal["debug", "info", "warn", "error"]], Field(description="Only logs at this level")
        ] = None,
        limit: Annotated[int, Field(ge=1, le=500, description="Max logs to return")] = 100,
        offset: Annotated[int, Field(ge=0, description="Pagination offset")] = 0,
        sort_order: Annotated[
            Literal["asc", "desc"], Field(description='"asc": oldest first; "desc": newest first')
        ] = "asc",
    ) -> str:
        """Read logs for a route action."""
        ouro = ctx.request_context.lifespan_context.ouro
        logs, pagination = _fetch_action_logs(
            ouro,
            action_id,
            level=level,
            limit=limit,
            offset=offset,
            sort_order=sort_order,
        )

        def _log_line(entry: dict[str, Any]) -> str:
            parts = [
                entry.get("level"),
                entry.get("event_type"),
                entry.get("created_at"),
            ]
            msg = entry.get("message") or entry.get("origin") or "(no message)"
            return markdown_bullet(str(msg), *parts)

        return truncate_response(
            render_markdown_list(
                logs,
                line_fn=_log_line,
                pagination=pagination,
                offset=offset,
                noun="log lines",
                empty_text="No logs.",
            )
        )


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def _serialize_result(result: Any) -> Any:
    """Ensure route results are JSON-serializable."""
    if result is None:
        return None
    if isinstance(result, (str, int, float, bool)):
        return result
    if isinstance(result, dict):
        return {k: _serialize_result(v) for k, v in result.items()}
    if isinstance(result, (list, tuple)):
        return [_serialize_result(item) for item in result]
    return str(result)
