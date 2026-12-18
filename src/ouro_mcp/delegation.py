"""Short-lived, read-only grants for the hosted MCP server.

Only the backend can register a turn. The caller's credential stays inside
the usual hosted MCP trust boundary. A grant is never an Ouro API token.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import time
from dataclasses import dataclass, field, replace
from uuid import UUID

from mcp.shared.exceptions import MCPError
from mcp_types import INVALID_REQUEST
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ouro_mcp.constants import GLOBAL_ORG_ID, OURO_MCP_OAUTH_SCOPE

PREFIX = "ouro_mcp_turn_"
SEARCH_TOOLS = frozenset(
    {
        "search_assets",
        "get_asset",
        "get_asset_connections",
        "query_dataset",
        "search_users",
        "get_user",
        "get_team",
        "get_team_feed",
        "list_teams",
        "list_comments",
    }
)
MAX_SECONDS = 180
MAX_GRANTS = 256


@dataclass(frozen=True)
class Grant:
    credential: str = field(repr=False)
    subject: str
    tools: frozenset[str]
    org: str
    team: str
    expires: int

    def search_args(self, args: dict) -> dict:
        # Same search defaults as the backend's scopeSearchArgs. Explicit
        # filters may widen the search within the caller's normal read access.
        if any(str(args.get(k) or "").strip() for k in ("org_id", "team_id")):
            return args
        if scope := str(args.get("scope") or "").strip():
            if scope in {"org", "personal", "shared", "purchased"}:
                return {**args, "org_id": self.org or GLOBAL_ORG_ID}
            return args
        if self.team:
            return {**args, "team_id": self.team}
        if self.org:
            return {**args, "org_id": self.org}
        return {**args, "scope": "all"}


# The hosted server runs one event loop. Losing the process revokes all grants.
_grants: dict[bytes, Grant] = {}


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def resolve(token: str) -> Grant | None:
    key = _digest(token)
    grant = _grants.get(key)
    if grant and grant.expires <= time.time():
        _grants.pop(key, None)
        return None
    return grant


async def manage_search_grant(request: Request) -> Response:
    from ouro_mcp.http_auth import OuroTokenVerifier, extract_api_key, http_mode

    secret = os.getenv("OURO_MCP_DELEGATION_SECRET")
    if (
        not http_mode()
        or not secret
        or not secrets.compare_digest(secret.encode(), request.headers.get("x-ouro-delegation-secret", "").encode())
    ):
        return Response(status_code=403)
    token = extract_api_key(request.headers)
    if not token:
        return Response(status_code=401)
    if request.method == "DELETE":
        _grants.pop(_digest(token), None)
        return Response(status_code=204)
    if token.startswith(PREFIX):
        return Response(status_code=403)
    actor = await OuroTokenVerifier().verify_token(token)
    if (
        not actor
        or not actor.subject
        or actor.subject != request.headers.get("x-ouro-subject")
        or OURO_MCP_OAUTH_SCOPE not in actor.scopes
    ):
        return Response(status_code=403)
    tools = frozenset(filter(None, request.headers.get("x-ouro-tools", "").split(",")))
    if not tools or not tools.issubset(SEARCH_TOOLS):
        return Response(status_code=403)
    try:
        org, team = (
            str(UUID(value)) if (value := request.headers.get(header)) else ""
            for header in ("x-ouro-org", "x-ouro-team")
        )
    except ValueError:
        return Response(status_code=400)
    if len(_grants) >= MAX_GRANTS:
        return Response(status_code=503)
    deadline = int(time.time()) + MAX_SECONDS
    expires = min(deadline, actor.expires_at or deadline)
    token = PREFIX + secrets.token_urlsafe(32)
    key = _digest(token)
    _grants[key] = Grant(actor.token, actor.subject, tools, org, team, expires)
    asyncio.get_running_loop().call_later(max(0, expires - time.time()), _grants.pop, key, None)
    return JSONResponse({"token": token, "expires_at": expires}, headers={"Cache-Control": "no-store"})


async def dispatch(grant: Grant, ctx, call_next):
    if ctx.method == "tools/list":
        result = await call_next(ctx)
        return {**result, "tools": [tool for tool in result["tools"] if tool["name"] in grant.tools]}
    if ctx.method in {"initialize", "notifications/initialized", "notifications/cancelled", "ping"}:
        return await call_next(ctx)
    params = ctx.params or {}
    name = params.get("name")
    if ctx.method != "tools/call" or not isinstance(name, str) or name not in grant.tools:
        raise MCPError(code=INVALID_REQUEST, message="Operation unavailable for this turn")
    if name == "search_assets":
        args = params.get("arguments", {})
        if not isinstance(args, dict):
            raise MCPError(code=INVALID_REQUEST, message="Invalid search arguments")
        ctx = replace(ctx, params={**params, "arguments": grant.search_args(args)})
    return await call_next(ctx)
