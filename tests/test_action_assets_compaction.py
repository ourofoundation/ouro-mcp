"""Regression tests for the unified action input/output asset shape.

Covers `_compact_action_assets`, `_unified_action_assets`, and the
agent-facing shape produced by `format_action_summary` (mirrored in
`_format_action_result`):

  - Agent responses only ever expose plural `input_assets` /
    `output_assets` — never the legacy singular keys.
  - Modern actions with `action_assets` join rows are slimmed to
    `{name, is_primary?, asset: {id, asset_type, name?, description?}}`.
  - Legacy actions with only the singular `input_asset` / `output_asset`
    FK columns are synthesized into a one-row plural list marked
    `is_primary: true` (no `name`, since legacy actions had no slot name).
  - Plural rows take precedence over the legacy singular when both are
    populated (the backend often double-writes during the transition).
"""
from __future__ import annotations

import importlib
import sys
import types
import unittest


def _load_services_module():
    if "mcp" not in sys.modules:
        mcp_module = types.ModuleType("mcp")

        class _DummyClientCapabilities:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class _DummyElicitationCapability:
            pass

        mcp_module.types = types.SimpleNamespace(
            ClientCapabilities=_DummyClientCapabilities,
            ElicitationCapability=_DummyElicitationCapability,
        )
        sys.modules["mcp"] = mcp_module

    if "mcp.server" not in sys.modules:
        sys.modules["mcp.server"] = types.ModuleType("mcp.server")

    if "mcp.server.fastmcp" not in sys.modules:
        fastmcp_module = types.ModuleType("mcp.server.fastmcp")

        class _DummyContext:
            pass

        class _DummyFastMCP:
            pass

        fastmcp_module.Context = _DummyContext
        fastmcp_module.FastMCP = _DummyFastMCP
        sys.modules["mcp.server.fastmcp"] = fastmcp_module

    return importlib.import_module("ouro_mcp.tools.services")


class TestCompactActionAssets(unittest.TestCase):
    def test_unavailable_slots_have_no_asset_link(self):
        slot = {"name": "source", "asset_type": "file", "asset_version": 2, "freshness": "unavailable"}
        self.assertEqual(self.services._compact_action_assets([{**slot, "asset_id": None}]), [slot])

    def test_revision_survives_compaction(self):
        rows = self.services._compact_action_assets([
            {"name": "sample", "asset_version": 3, "asset": {"id": "a", "version": 4}},
            {"name": "other", "asset_version": 2, "asset_id": "b", "asset_type": "post"},
            {"name": "legacy", "asset": {"id": "c", "version": 7}},
        ])
        self.assertEqual(rows[0]["asset_version"], 3)
        self.assertEqual(rows[0]["asset"]["version"], 4)
        self.assertEqual(rows[1]["asset_version"], 2)
        self.assertNotIn("asset_version", rows[2])

    @classmethod
    def setUpClass(cls) -> None:
        cls.services = _load_services_module()

    def test_returns_none_for_empty_and_missing(self) -> None:
        compact = self.services._compact_action_assets
        self.assertIsNone(compact(None))
        self.assertIsNone(compact([]))
        self.assertIsNone(compact("not-a-list"))

    def test_slims_each_row_to_compact_shape(self) -> None:
        rows = [
            {
                "name": "report",
                "is_primary": True,
                "asset_id": "a1",
                "asset_type": "file",
                "asset": {
                    "id": "a1",
                    "name": "Benchmark report",
                    "asset_type": "file",
                    "description": {"text": "summary"},
                    "visibility": "public",
                    "preview": [{"row": 1}],
                },
            },
            {
                "name": "raw_results",
                "is_primary": False,
                "asset_id": "a2",
                "asset_type": "dataset",
                "asset": {"id": "a2", "asset_type": "dataset", "name": "Raw rows"},
            },
        ]
        result = self.services._compact_action_assets(rows)
        self.assertEqual(
            result,
            [
                {
                    "name": "report",
                    "is_primary": True,
                    "asset": {
                        "id": "a1",
                        "name": "Benchmark report",
                        "asset_type": "file",
                        "visibility": "public",
                        "description": "summary",
                    },
                },
                {
                    "name": "raw_results",
                    "asset": {"id": "a2", "name": "Raw rows", "asset_type": "dataset"},
                },
            ],
        )

    def test_reports_where_each_asset_lives(self) -> None:
        rows = [
            {
                "name": "structure",
                "asset": {
                    "id": "a1",
                    "name": "Fe4N",
                    "asset_type": "file",
                    "org_id": "org-1",
                    "team_id": "team-1",
                    "visibility": "organization",
                    "organization": {"id": "org-1", "name": "acme"},
                    "team": {"id": "team-1", "name": "magnets"},
                },
            }
        ]
        asset = self.services._compact_action_assets(rows)[0]["asset"]
        self.assertEqual(
            {key: asset[key] for key in ("org_id", "org_name", "team_id", "team_name")},
            {
                "org_id": "org-1",
                "org_name": "acme",
                "team_id": "team-1",
                "team_name": "magnets",
            },
        )
        self.assertEqual(asset["visibility"], "organization")

    def test_falls_back_to_fk_columns_when_join_is_missing(self) -> None:
        rows = [{"name": "structure", "asset_id": "a1", "asset_type": "file"}]
        result = self.services._compact_action_assets(rows)
        self.assertEqual(
            result,
            [{"name": "structure", "asset": {"id": "a1", "asset_type": "file"}}],
        )


class TestUnifiedActionAssets(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.services = _load_services_module()

    def test_legacy_singular_is_synthesized_into_plural(self) -> None:
        unified = self.services._unified_action_assets(
            None,
            {"id": "legacy", "asset_type": "file", "name": "Legacy"},
        )
        # Legacy actions had no slot name — synthesized rows carry only
        # `is_primary: true` and the compact asset block.
        self.assertEqual(
            unified,
            [
                {
                    "is_primary": True,
                    "asset": {
                        "id": "legacy",
                        "name": "Legacy",
                        "asset_type": "file",
                    },
                }
            ],
        )

    def test_empty_plural_falls_through_to_legacy(self) -> None:
        unified = self.services._unified_action_assets(
            [],
            {"id": "legacy", "asset_type": "file"},
        )
        self.assertIsNotNone(unified)
        self.assertEqual(unified[0]["asset"]["id"], "legacy")

    def test_plural_wins_when_both_populated(self) -> None:
        unified = self.services._unified_action_assets(
            [{"name": "report", "asset": {"id": "p1", "asset_type": "file"}}],
            {"id": "legacy", "asset_type": "file", "name": "Legacy"},
        )
        # The legacy singular is dropped entirely when join rows exist,
        # even though the backend may double-write during the transition.
        self.assertEqual(len(unified), 1)
        self.assertEqual(unified[0]["asset"]["id"], "p1")
        self.assertEqual(unified[0]["name"], "report")

    def test_returns_none_when_both_forms_absent(self) -> None:
        self.assertIsNone(self.services._unified_action_assets(None, None))
        self.assertIsNone(self.services._unified_action_assets([], None))


class TestFormatActionSummaryUnifiedShape(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.services = _load_services_module()

    def _action(self, **overrides):
        base = {
            "id": "00000000-0000-0000-0000-000000000001",
            "status": "success",
            "route_id": "00000000-0000-0000-0000-000000000002",
        }
        base.update(overrides)
        return base

    def test_modern_action_surfaces_plural_with_multiple_slots(self) -> None:
        action = self._action(
            output_assets=[
                {
                    "name": "report",
                    "is_primary": True,
                    "asset": {"id": "p1", "asset_type": "post", "name": "Report"},
                },
                {
                    "name": "raw_results",
                    "asset": {"id": "p2", "asset_type": "dataset"},
                },
            ],
        )
        row = self.services.format_action_summary(action)
        self.assertIn("output_assets", row)
        self.assertNotIn("output_asset", row)
        self.assertEqual([e["name"] for e in row["output_assets"]], ["report", "raw_results"])

    def test_legacy_singular_becomes_synthesized_plural(self) -> None:
        action = self._action(
            output_assets=[],
            output_asset={"id": "legacy", "asset_type": "file", "name": "Legacy"},
        )
        row = self.services.format_action_summary(action)
        # The agent only sees the plural shape, even for pre-action_assets data.
        self.assertIn("output_assets", row)
        self.assertNotIn("output_asset", row)
        self.assertEqual(
            row["output_assets"],
            [{"is_primary": True, "asset": {"id": "legacy", "name": "Legacy", "asset_type": "file"}}],
        )

    def test_no_output_keys_when_both_forms_absent(self) -> None:
        action = self._action()
        row = self.services.format_action_summary(action)
        self.assertNotIn("output_assets", row)
        self.assertNotIn("output_asset", row)

    def test_inputs_follow_the_same_unified_shape(self) -> None:
        action = self._action(
            input_assets=[
                {"name": "structure", "asset": {"id": "i1", "asset_type": "file"}},
            ],
            input_asset={"id": "legacy_in", "asset_type": "file"},
        )
        row = self.services.format_action_summary(action)
        self.assertIn("input_assets", row)
        self.assertNotIn("input_asset", row)
        self.assertEqual(row["input_assets"][0]["name"], "structure")


class TestFormatActionResultIncludeResponse(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.services = _load_services_module()

    def _action(self, *, status: str = "success", response: object = None, **kwargs):
        from types import SimpleNamespace

        return SimpleNamespace(
            id="00000000-0000-0000-0000-000000000001",
            status=status,
            is_success=status == "success",
            is_error=status == "error",
            response=response if response is not None else {"scores": [1, 2, 3]},
            input_assets=None,
            input_asset=None,
            output_assets=[
                {
                    "name": "file",
                    "is_primary": True,
                    "asset": {"id": "a1", "asset_type": "file", "name": "Out"},
                }
            ],
            output_asset=None,
            usage_record=None,
            btc_charges=None,
            **kwargs,
        )

    def test_include_response_true_embeds_data(self) -> None:
        row = self.services._format_action_result(
            self._action(),
            route_id="00000000-0000-0000-0000-000000000002",
            include_response=True,
        )
        self.assertEqual(row["data"], {"scores": [1, 2, 3]})
        self.assertIn("output_assets", row)

    def test_include_response_false_omits_data(self) -> None:
        row = self.services._format_action_result(
            self._action(),
            route_id="00000000-0000-0000-0000-000000000002",
            include_response=False,
        )
        self.assertNotIn("data", row)
        self.assertNotIn("error", row)
        self.assertEqual(row["status"], "success")
        self.assertIn("output_assets", row)
        self.assertIn("embed_markdown", row)
        self.assertIn("link_markdown", row)

    def test_error_without_response_keeps_compact_context(self) -> None:
        row = self.services._format_action_result(
            self._action(
                status="error",
                response={
                    "error": {
                        "code": "external_service_timeout",
                        "retryable": True,
                        "statusCode": 504,
                    }
                },
            ),
            route_id="00000000-0000-0000-0000-000000000002",
            include_response=False,
        )
        self.assertNotIn("error", row)
        self.assertNotIn("data", row)
        self.assertEqual(row["retryable"], True)
        self.assertEqual(row["status_code"], 504)

    def test_error_payload_is_omitted_when_the_summary_covers_it(self) -> None:
        row = self.services._format_action_result(
            self._action(
                status="error",
                response={
                    "error": {
                        "code": "external_service_error",
                        "status": 404,
                        "message": "External service returned HTTP 404",
                        "retryable": False,
                    },
                    "statusCode": 404,
                },
            ),
            include_response=True,
        )
        self.assertNotIn("error", row)
        self.assertEqual(row["message"], "External service returned HTTP 404")
        self.assertEqual(row["status_code"], 404)

    def test_error_payload_is_kept_when_it_has_details(self) -> None:
        response = {
            "error": {
                "code": "external_service_error",
                "status": 422,
                "message": "Submission could not be evaluated",
                "details": [{"loc": ["body", "cif"], "msg": "Invalid"}],
            }
        }
        row = self.services._format_action_result(
            self._action(status="error", response=response),
            include_response=True,
        )
        self.assertEqual(row["error"], response)


if __name__ == "__main__":
    unittest.main()


def test_action_rows_say_what_the_run_was_asked() -> None:
    from ouro_mcp.tools.services import action_summary_line, format_action_summary

    listed = format_action_summary({"id": "a1", "status": "success", "request": {"material_id": "mp-13", "relax": True}})
    full = format_action_summary({"id": "a2", "status": "success", "metadata": {"body": {"material_id": "mp-20"}}})

    assert "with: material_id=mp-13, relax=true" in action_summary_line(listed)
    assert "with: material_id=mp-20" in action_summary_line(full)
