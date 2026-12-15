from __future__ import annotations

from types import SimpleNamespace

from ouro_mcp.pricing import (
    format_monetization_block,
)
from ouro_mcp.routes import (
    route_input_assets_summary,
    route_output_assets_for_body,
    route_output_assets_summary,
    route_properties_for_body,
    route_request_body_without_input_assets,
    route_response_charts_summary,
)
from ouro_mcp.tools.assets import _format_asset_detail
from ouro_mcp.tools.services import _format_route_cost_preview


def test_route_request_body_hides_asset_input_schema() -> None:
    route = SimpleNamespace(
        input_type=None,
        input_assets={
            "structure": {"asset_type": "file"},
            "reference_dataset": {"asset_type": "dataset"},
        },
        request_body={
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["structure", "threshold"],
                        "properties": {
                            "structure": {"type": "object"},
                            "reference_dataset": {"type": "object"},
                            "threshold": {"type": "number"},
                        },
                    }
                }
            }
        },
    )

    cleaned = route_request_body_without_input_assets(route)
    properties = cleaned["content"]["application/json"]["schema"]["properties"]

    assert set(properties) == {"threshold"}
    assert cleaned["content"]["application/json"]["schema"]["required"] == ["threshold"]
    assert route_input_assets_summary(route) == {
        "structure": {"asset_type": "file"},
        "reference_dataset": {"asset_type": "dataset"},
    }


def test_route_input_assets_summary_returns_supported_metadata() -> None:
    route = SimpleNamespace(
        input_type=None,
        input_assets={
            "file": {
                "asset_type": "file",
                "file_extensions": ["cif"],
            },
        },
    )

    assert route_input_assets_summary(route) == {
        "file": {"asset_type": "file", "file_extensions": ["cif"]}
    }


def test_route_input_assets_summary_synthesizes_legacy_input_type() -> None:
    route = SimpleNamespace(
        input_type="file",
        input_assets=None,
        input_filter=None,
        input_file_extension="cif",
        input_file_extensions=None,
    )

    assert route_input_assets_summary(route) == {
        "file": {
            "asset_type": "file",
            "primary": True,
            "file_extensions": ["cif"],
        }
    }


def test_route_input_assets_summary_fills_sparse_keyed_from_legacy() -> None:
    route = SimpleNamespace(
        input_type="file",
        input_assets={"file": {}},
        input_filter=None,
        input_file_extension="cif",
        input_file_extensions=None,
    )

    assert route_input_assets_summary(route) == {
        "file": {
            "asset_type": "file",
            "primary": True,
            "file_extensions": ["cif"],
        }
    }


def test_route_input_assets_summary_reads_pydantic_declarations() -> None:
    declaration = SimpleNamespace(
        model_dump=lambda exclude_none=True: {
            "asset_type": "file",
            "primary": True,
            "file_extensions": ["cif"],
        }
    )
    route = SimpleNamespace(
        input_type="file",
        input_assets={"file": declaration},
        input_filter=None,
        input_file_extension=None,
        input_file_extensions=None,
    )

    assert route_input_assets_summary(route) == {
        "file": {
            "asset_type": "file",
            "primary": True,
            "file_extensions": ["cif"],
        }
    }


def test_route_output_assets_summary_prefers_plural_declarations() -> None:
    route = SimpleNamespace(
        output_type="file",
        output_assets={
            "primary_file": {
                "asset_type": "file",
                "primary": True,
                "file_extensions": ["cif"],
            },
            "audit_log": {"asset_type": "post"},
        },
        output_file_extension=None,
    )

    assert route_output_assets_summary(route) == {
        "primary_file": {
            "asset_type": "file",
            "primary": True,
            "file_extensions": ["cif"],
        },
        "audit_log": {"asset_type": "post"},
    }


def test_route_output_assets_summary_keeps_optional_and_embedding() -> None:
    declarations = {
        "report": {"asset_type": "post", "primary": True, "optional": True},
        "candidate_cifs": {
            "asset_type": "file",
            "file_extensions": ["zip"],
            "contains_file_extensions": ["cif"],
            "optional": True,
            "embedded_in": "report",
        },
    }
    route = SimpleNamespace(
        output_type="post", output_assets=declarations, output_file_extension=None
    )

    assert route_output_assets_summary(route) == declarations


def test_route_output_assets_for_body_resolves_when() -> None:
    declarations = {
        "report": {"asset_type": "post", "primary": True, "when": {"include_report": True}},
        "summary": {"asset_type": "file", "embedded_in": "report"},
        "phases_dataset": {"asset_type": "dataset", "when": {"include_dataset": True}},
    }
    route = SimpleNamespace(
        output_type="post",
        output_assets=declarations,
        output_file_extension=None,
        request_body={
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "include_report": {"type": "boolean", "default": False},
                            "include_dataset": {"type": "boolean", "default": False},
                        },
                    }
                }
            }
        },
    )

    assert route_output_assets_summary(route)["report"]["when"] == {"include_report": True}

    off = route_output_assets_for_body(route, {})
    assert off["report"]["will_create"] is False
    assert off["summary"]["will_create"] is True
    assert "embedded" not in off["summary"]
    assert off["phases_dataset"]["will_create"] is False

    on = route_output_assets_for_body(route, {"include_report": True})
    assert on["report"]["will_create"] is True
    assert on["summary"]["embedded"] is True
    assert on["phases_dataset"]["will_create"] is False


def test_route_output_assets_summary_synthesizes_legacy_output_type() -> None:
    route = SimpleNamespace(
        output_type="post",
        output_assets=None,
        output_file_extension=None,
    )

    assert route_output_assets_summary(route) == {
        "post": {"asset_type": "post", "primary": True}
    }


def test_route_output_assets_summary_returns_none_when_no_outputs() -> None:
    route = SimpleNamespace(output_type=None, output_assets=None)
    assert route_output_assets_summary(route) is None


def test_btc_pay_per_use_cost_summary_uses_sats() -> None:
    asset = SimpleNamespace(
        monetization="pay-per-use",
        price_currency="btc",
        unit_cost=100.0,
        cost_unit="call",
        cost_accounting="fixed",
    )

    assert format_monetization_block(asset) == {
        "monetization": "pay-per-use",
        "price_currency": "btc",
        "unit_cost": 100.0,
        "cost_unit": "call",
        "cost_accounting": "fixed",
        "cost_summary": "100 sats per call (BTC)",
    }


def test_btc_route_cost_preview_uses_sats() -> None:
    route = SimpleNamespace(
        monetization="pay-per-use",
        price_currency="btc",
        unit_cost=100.0,
        cost_unit="call",
        cost_accounting="fixed",
    )

    assert _format_route_cost_preview(route) == {
        "monetization": "pay-per-use",
        "price_currency": "btc",
        "warning": "This route will charge the caller when executed.",
        "unit_cost": 100.0,
        "cost_unit": "call",
        "cost_accounting": "fixed",
        "cost_summary": "100 sats per call (BTC)",
    }


class _FakeAssets:
    def actions(self, asset_id: str, *, role: str = "both", **kwargs):  # noqa: ARG002
        return {"created_by": None, "as_input": []}

    def connections(self, asset_id: str):  # noqa: ARG002
        return None

    def tags(self, asset_id: str):  # noqa: ARG002
        return None


class _FakeServices:
    def read_routes(self, service_id: str):  # noqa: ARG002
        return [
            SimpleNamespace(
                id="route-1",
                name="Analyze File",
                route=SimpleNamespace(
                    method="POST",
                    path="/internal/analyze",
                    description="Analyze a file",
                ),
            )
        ]


def _asset(**overrides):
    base = {
        "id": "asset-1",
        "name": "Asset",
        "asset_type": "route",
        "visibility": "public",
        "created_at": None,
        "last_updated": None,
        "description": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_route_detail_hides_http_method_and_path() -> None:
    detail = _format_asset_detail(
        _asset(
            route=SimpleNamespace(
                method="POST",
                path="/internal/analyze",
                description="Analyze a file",
                parameters=None,
                request_body={},
                input_assets={"file": {"asset_type": "file"}},
                input_type="file",
                output_type=None,
            )
        ),
        SimpleNamespace(assets=_FakeAssets()),
    )

    assert "method" not in detail
    assert "path" not in detail
    assert "input_type" not in detail
    assert detail["input_assets"] == {"file": {"asset_type": "file"}}


def test_service_route_list_hides_http_method_and_path() -> None:
    detail = _format_asset_detail(
        _asset(asset_type="service"),
        SimpleNamespace(assets=_FakeAssets(), services=_FakeServices()),
    )

    assert detail["routes"] == [
        {"id": "route-1", "name": "Analyze File", "description": "Analyze a file"}
    ]


def test_composed_request_body_still_hides_input_assets() -> None:
    route = SimpleNamespace(
        input_type=None,
        input_assets={"structure": {"asset_type": "file", "primary": True}},
        request_body={
            "content": {
                "application/json": {
                    "schema": {
                        "anyOf": [
                            {
                                "type": "object",
                                "required": ["structure", "steps"],
                                "properties": {
                                    "structure": {"type": "object"},
                                    "steps": {"type": "integer"},
                                },
                            },
                            {"type": "null"},
                        ]
                    }
                }
            }
        },
    )

    cleaned = route_request_body_without_input_assets(route)
    variant = cleaned["content"]["application/json"]["schema"]["anyOf"][0]
    assert set(variant["properties"]) == {"steps"}
    assert variant["required"] == ["steps"]
    # The route's own schema is untouched
    original = route.request_body["content"]["application/json"]["schema"]["anyOf"][0]
    assert "structure" in original["properties"]


def test_legacy_only_output_is_always_created() -> None:
    route = SimpleNamespace(output_type="file", output_assets=None, output_file_extension="cif")
    assert route_output_assets_for_body(route, {})["file"]["will_create"] is True


def test_properties_for_body_follow_when() -> None:
    route = SimpleNamespace(
        properties=[
            {"property": "energy_above_hull", "value": "e", "method": "Orb v3",
             "when": {"energy_surface": "orb"}},
            {"property": "energy_above_hull", "value": "e", "method": "PBE",
             "when": {"energy_surface": "pbe"}, "uncertainty": "e_err"},
        ],
        request_body={
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {"energy_surface": {"type": "string", "default": "orb"}},
                    }
                }
            }
        },
    )

    default = route_properties_for_body(route, {})
    assert [p["will_record"] for p in default] == [True, False]
    assert default[1]["uncertainty"] == "e_err"
    pbe = route_properties_for_body(route, {"energy_surface": "pbe"})
    assert [p["will_record"] for p in pbe] == [False, True]


def test_response_charts_summary_names_list_and_dataset() -> None:
    route = SimpleNamespace(
        response_charts=[
            {"data": "magnetization_curve", "title": "Magnetization curve",
             "dataset": "magnetization_curve_dataset", "config": {"type": "line"}},
            {"data": "shells", "title": "Exchange", "config": {"type": "bar"}},
        ]
    )
    assert route_response_charts_summary(route) == [
        {"title": "Magnetization curve", "data": "magnetization_curve",
         "dataset": "magnetization_curve_dataset"},
        {"title": "Exchange", "data": "shells"},
    ]
    assert route_response_charts_summary(SimpleNamespace(response_charts=None)) is None


def test_route_output_assets_summary_keeps_role() -> None:
    route = SimpleNamespace(
        output_type="file",
        output_assets={
            "file": {"asset_type": "file", "primary": True, "role": "variant"},
            "trajectory": {"asset_type": "file", "role": "supporting"},
            # a spec that still uses the older name
            "relaxed": {"asset_type": "file", "role": "version"},
            "log": {"asset_type": "file"},
        },
        output_file_extension=None,
    )

    summary = route_output_assets_summary(route)
    assert summary["file"]["role"] == "variant"
    assert summary["trajectory"]["role"] == "supporting"
    assert summary["relaxed"]["role"] == "variant"
    assert "role" not in summary["log"]


def test_full_asset_lists_what_came_from_it() -> None:
    from ouro_mcp.tools.assets import _derived_part

    run = SimpleNamespace(action_id="act-1", route={"id": "r", "name": "Phonon dispersion"})
    derived = [
        SimpleNamespace(
            id=f"d{i}", name=f"Derived {i}", asset_type="file", lineage_role="result", run=run
        )
        for i in range(25)
    ]
    assets = SimpleNamespace(
        actions=lambda *a, **k: SimpleNamespace(created_by=None),
        connections=lambda *a, **k: [],
        tags=lambda *a, **k: [],
        lineage=lambda *a, **k: SimpleNamespace(derived=derived, truncated=False),
    )
    result = _derived_part(SimpleNamespace(assets=assets), "a")

    assert len(result["derived"]) == 20
    assert result["derived_has_more"] is True
    assert result["derived"][0] == {
        "id": "d0",
        "name": "Derived 0",
        "asset_type": "file",
        "lineage_role": "result",
        "action_id": "act-1",
        "route_name": "Phonon dispersion",
    }


def test_route_description_survives_truncated_rich_text() -> None:
    from ouro_mcp.routes import route_description_markdown

    cut_off = '{"text":"Predict the Curie temperature (K).\nInput: CIF.","json":{"type":"doc","content":[{"type":"parag'
    assert route_description_markdown(cut_off) == "Predict the Curie temperature (K).\nInput: CIF."


def test_route_description_cut_inside_its_text() -> None:
    from ouro_mcp.routes import route_description_markdown

    assert route_description_markdown('{"text":"Infer moments.\\n\\n**Outputs**\\n- Site mom') == (
        "Infer moments.\n\n**Outputs**\n- Site mom"
    )


def test_compatible_route_row_reads_free_and_stored_json_descriptions() -> None:
    from ouro_mcp.tools.assets import _compatible_route_row

    route = SimpleNamespace(
        id="r1",
        name="Predict Tc",
        asset_type="route",
        description=None,
        route=SimpleNamespace(description='{"text":"Predict the Curie temperature.","json":{"type":"doc"}}'),
        monetization="pay-per-use",
        unit_cost=0,
        unit_cost_usd=None,
        unit_cost_sats=None,
        price=0,
        total_uses=6661,
        user={"username": "hermes"},
    )

    row = _compatible_route_row(route)

    assert "price" not in row  # pay-per-use at zero reads as free
    assert row["description"] == "Predict the Curie temperature."
    assert row["runs"] == 6661


def test_compatible_route_row_keeps_your_last_run() -> None:
    from ouro_mcp.tools.assets import _compatible_route_row

    route = SimpleNamespace(
        id="r1",
        name="Predict Tc",
        asset_type="route",
        description="Predict the Curie temperature.",
        route=None,
        price=None,
        total_uses=3,
        user={"username": "hermes"},
        last_used_at="2026-10-21T13:58:40.552229+00:00",
    )

    row = _compatible_route_row(route)

    assert row["last_run"] == "2026-10-21T13:58:40.552229+00:00"
    assert "last_run" not in _compatible_route_row(SimpleNamespace(**{**vars(route), "last_used_at": None}))
