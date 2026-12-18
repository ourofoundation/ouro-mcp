import json
import os
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from starlette.requests import Request

from ouro_mcp import delegation, http_auth
from ouro_mcp.constants import GLOBAL_ORG_ID

ORG = "11111111-1111-1111-1111-111111111111"
TEAM = "22222222-2222-2222-2222-222222222222"


def request(token, method="POST", **extra):
    headers = {
        "authorization": "Bearer " + token,
        "x-ouro-delegation-secret": "control",
        "x-ouro-subject": "reader",
        "x-ouro-tools": "search_assets,get_asset",
        **extra,
    }
    return Request(
        {"type": "http", "method": method, "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
    )


class DelegationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        http_auth.set_http_mode(True)
        self.addCleanup(http_auth.set_http_mode, False)
        self.addCleanup(delegation._grants.clear)
        env = patch.dict(os.environ, OURO_MCP_DELEGATION_SECRET="control")
        env.start()
        self.addCleanup(env.stop)
        identity = patch.object(
            http_auth, "client_for_credential", return_value=SimpleNamespace(user=SimpleNamespace(id="reader"))
        )
        self.client = identity.start()
        self.addCleanup(identity.stop)

    async def issue(self, **headers):
        response = await delegation.manage_search_grant(request("user-token", **headers))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn(b"user-token", response.body)
        return json.loads(response.body)["token"]

    async def run_op(self, token, method, handler, **params):
        ctx = ServerRequestContext(
            session=None,
            lifespan_context=None,
            protocol_version="test",
            request=request(token, **{"x-ouro-org": TEAM}),
            method=method,
            params=params,
        )
        return await http_auth.ApiKeyMiddleware()(ctx, handler)

    async def test_control_auth_expiry_and_no_chaining(self):
        for secret in ["", "invalid"]:
            resp = await delegation.manage_search_grant(request("user-token", **{"x-ouro-delegation-secret": secret}))
            self.assertEqual(resp.status_code, 403)
        self.client.assert_not_called()
        token = await self.issue()
        self.assertEqual((await delegation.manage_search_grant(request(token))).status_code, 403)
        verified = await http_auth.OuroTokenVerifier().verify_token(token)
        self.assertEqual(verified.subject, "reader")
        self.assertLessEqual(verified.expires_at, time.time() + 180)
        with patch.object(delegation.time, "time", return_value=verified.expires_at):
            self.assertIsNone(await http_auth.OuroTokenVerifier().verify_token(token))
        self.client.assert_called_once()

    async def test_revoke_denies_even_after_verification(self):
        token = await self.issue()
        other = await self.issue()
        self.assertIsNotNone(await http_auth.OuroTokenVerifier().verify_token(token))
        for _ in range(2):
            self.assertEqual((await delegation.manage_search_grant(request(token, "DELETE"))).status_code, 204)
        handler = AsyncMock()
        with self.assertRaises(MCPError):
            await self.run_op(token, "tools/call", handler, name="get_asset")
        handler.assert_not_awaited()
        self.assertIsNotNone(delegation.resolve(other))

    async def test_refuses_another_subject_or_wider_policy(self):
        for headers in [{"x-ouro-subject": "another"}, {"x-ouro-tools": "create_file"}, {"x-ouro-tools": ""}]:
            response = await delegation.manage_search_grant(request("user-token", **headers))
            self.assertEqual(response.status_code, 403)
        self.assertFalse(delegation._grants)

    async def test_revoke_during_read_discards_the_result(self):
        token = await self.issue()

        async def read(ctx):
            await delegation.manage_search_grant(request(token, "DELETE"))
            return {"content": "private"}

        with self.assertRaises(MCPError):
            await self.run_op(token, "tools/call", read, name="get_asset")
        self.assertIsNone(http_auth._api_key.get())

    async def test_hides_and_refuses_out_of_scope_operations(self):
        token = await self.issue()
        names = [
            "get_asset",
            "list_comments",
            "get_balance",
            "list_conversations",
            "create_file",
            "get_action",
            "unknown",
        ]
        result = await self.run_op(
            token, "tools/list", AsyncMock(return_value={"tools": [{"name": name} for name in names]})
        )
        self.assertEqual(result, {"tools": [{"name": "get_asset"}]})
        handler = AsyncMock()
        for method, name in [("tools/call", name) for name in names[1:]] + [
            ("resources/read", "get_asset"),
            ("prompts/get", "get_asset"),
        ]:
            with self.assertRaises(MCPError):
                await self.run_op(token, method, handler, name=name)
        handler.assert_not_awaited()

    async def test_scope_defaults_and_context_restoration(self):
        token = await self.issue(**{"x-ouro-org": ORG, "x-ouro-team": TEAM})

        async def inspect(ctx):
            http_auth.current_ouro()
            self.client.assert_called_with("user-token", organization=ORG, team="")
            return ctx.params["arguments"]

        args = await self.run_op(token, "tools/call", inspect, name="search_assets", arguments={"query": "thermal"})
        self.assertEqual(args, {"query": "thermal", "team_id": TEAM})
        self.assertIsNone(http_auth._api_key.get())
        self.assertEqual(http_auth._pin.get(), ("", ""))
        grant = delegation.resolve(token)
        self.assertEqual(grant.search_args({"scope": "personal"}), {"scope": "personal", "org_id": ORG})
        self.assertEqual(grant.search_args({"scope": "all"}), {"scope": "all"})
        self.assertEqual(replace(grant, team="").search_args({}), {"org_id": ORG})
        personal = replace(grant, team="", org="")
        self.assertEqual(personal.search_args({}), {"scope": "all"})
        self.assertEqual(personal.search_args({"scope": "shared"}), {"scope": "shared", "org_id": GLOBAL_ORG_ID})
