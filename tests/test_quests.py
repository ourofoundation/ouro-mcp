from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from mcp.server.fastmcp import FastMCP
from ouro.models import Entry, LeaderboardPage, Page, QuestItem

from ouro_mcp.tools.quests import (
    EvalStaticInput,
    SubmissionAssetDeclaration,
    register,
)

QUEST_ID = "019df875-7957-7888-888f-f8140ff62900"
ITEM_ID = "019df875-7957-7888-888f-f8140ff62901"
ENTRY_ID = "019df875-7957-7888-888f-f8140ff62902"
ACTION_ID = "019df875-7957-7888-888f-f8140ff62903"
ADA_ID = "019df875-7957-7888-888f-f8140ff62904"
RUN_ID = "019df875-7957-7888-888f-f8140ff62905"
HULL_ROUTE_ID = "019df875-7957-7888-888f-f8140ff62906"
MAE_ROUTE_ID = "019df875-7957-7888-888f-f8140ff62907"

EVALUATOR = {
    "steps": {
        "hull": {
            "route_id": HULL_ROUTE_ID,
            "inputs": {"structure": "inputs.structure"},
        },
        "mae": {
            "route_id": MAE_ROUTE_ID,
            "inputs": {"structure": "hull.relaxed"},
            "after": ["stable"],
        },
    },
    "gates": {"stable": "hull.e_above_hull <= 0.075"},
    "categories": {"anisotropy": "min(mae.k1, 1)"},
    "score": "100 * anisotropy",
    "pass": {"min": 50},
}


def _run(**overrides) -> dict:
    """An evaluation run as the API returns it: the hull step done, the gate failed."""
    return {
        "id": RUN_ID,
        "quest_id": QUEST_ID,
        "item_id": ITEM_ID,
        "entry_id": None,
        "purpose": "test",
        "status": "completed",
        "steps": {
            "hull": {
                "status": "success",
                "route_id": HULL_ROUTE_ID,
                "action_id": ACTION_ID,
            },
            "mae": {
                "status": "skipped",
                "route_id": MAE_ROUTE_ID,
                "reason": 'Gate "stable" did not pass',
            },
        },
        "score": None,
        "passed": False,
        "gates": {"stable": False},
        "categories": None,
        "error": None,
        **overrides,
    }


class _CaptureMCP:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, **_kwargs):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


class _FakeModel(SimpleNamespace):
    def model_dump(self, mode: str = "json") -> dict:
        return dict(self.__dict__)


class _FakeContent:
    def __init__(self) -> None:
        self.text = ""

    def from_markdown(self, markdown: str) -> None:
        self.text = markdown


class _FakeQuests:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create_items(self, quest_id: str, items):
        self.calls.append(
            {"method": "create_items", "quest_id": quest_id, "items": items}
        )

        def _desc(item):
            raw = item if isinstance(item, str) else item.get("description")
            if hasattr(raw, "text") and not isinstance(raw, (str, dict)):
                return raw.text
            return raw

        return [
            _FakeModel(
                id=f"item-{idx}",
                description=_desc(item),
                status="pending",
                sort_order=idx,
                expected_asset_type=(
                    None
                    if isinstance(item, str)
                    else item.get("expected_asset_type")
                ),
                reward_currency=(
                    "btc"
                    if isinstance(item, str)
                    else item.get("reward_currency", "btc")
                ),
                reward_amount=(
                    0
                    if isinstance(item, str)
                    else int(item.get("reward_amount", 0))
                ),
                evaluator=(
                    None if isinstance(item, str) else item.get("evaluator")
                ),
                eval_route_id=(
                    None if isinstance(item, str) else item.get("eval_route_id")
                ),
                eval_score_path=(
                    None if isinstance(item, str) else item.get("eval_score_path")
                ),
                eval_categories_path=(
                    None
                    if isinstance(item, str)
                    else item.get("eval_categories_path")
                ),
                eval_pass_min=(
                    None if isinstance(item, str) else item.get("eval_pass_min")
                ),
                eval_pass_max=(
                    None if isinstance(item, str) else item.get("eval_pass_max")
                ),
                leaderboard_enabled=(
                    False
                    if isinstance(item, str)
                    else bool(item.get("leaderboard_enabled"))
                ),
                leaderboard_order=(
                    None if isinstance(item, str) else item.get("leaderboard_order")
                ),
                eval_input_key=(
                    None if isinstance(item, str) else item.get("eval_input_key")
                ),
                submission_assets=(
                    None if isinstance(item, str) else item.get("submission_assets")
                ),
                eval_static_inputs=(
                    None if isinstance(item, str) else item.get("eval_static_inputs")
                ),
            )
            for idx, item in enumerate(items)
        ]

    def list_assigned_items(self, **kwargs) -> Page[QuestItem]:
        self.calls.append({"method": "list_assigned_items", **kwargs})
        return Page[QuestItem].model_validate(
            {
                "data": [
                    {
                        "id": ITEM_ID,
                        "quest_id": QUEST_ID,
                        "description": {
                            "text": "Assigned task",
                            "json": {
                                "type": "doc",
                                "content": [
                                    {
                                        "type": "paragraph",
                                        "content": [
                                            {"type": "text", "text": "Assigned task"}
                                        ],
                                    }
                                ],
                            },
                        },
                        "status": "pending",
                    }
                ],
                "hasMore": False,
            }
        )

    def list_items(self, quest_id: str):
        self.calls.append({"method": "list_items", "quest_id": quest_id})
        return [
            _FakeModel(
                id="item-1",
                description="Evaluate a structure",
                status="pending",
                sort_order=1,
                reward_currency="btc",
                reward_amount=0,
                assignee_id=None,
                waiting_on=None,
                waiting_until=None,
                child_quest_id=None,
                notes=None,
                leaderboard_enabled=False,
                submission_assets={
                    "structure": {
                        "asset_type": "file",
                        "required": True,
                        "file_extensions": ["cif"],
                    }
                },
                eval_static_inputs={
                    "reference": {
                        "asset_id": "asset-reference",
                        "asset_type": "dataset",
                    }
                },
                contributor_keys=[{"key": "structure", "required": True}],
            )
        ]

    def update_item(self, quest_id: str, item_id: str, **kwargs):
        self.calls.append(
            {
                "method": "update_item",
                "quest_id": quest_id,
                "item_id": item_id,
                **kwargs,
            }
        )
        description = kwargs.get("description", "updated")
        if hasattr(description, "text") and not isinstance(description, (str, dict)):
            description = description.text
        return _FakeModel(
            id=item_id,
            description=description,
            status=kwargs.get("status", "pending"),
            sort_order=0,
            reward_currency=kwargs.get("reward_currency", "btc"),
            reward_amount=kwargs.get("reward_amount", 0),
            leaderboard_enabled=kwargs.get("leaderboard_enabled"),
            leaderboard_order=kwargs.get("leaderboard_order"),
            evaluator=kwargs.get("evaluator"),
        )

    def rescore_item(self, quest_id: str, item_id: str, reuse_steps: bool = False):
        self.calls.append(
            {
                "method": "rescore_item",
                "quest_id": quest_id,
                "item_id": item_id,
                "reuse_steps": reuse_steps,
            }
        )
        return {"started": [{"entry_id": "e1", "run_id": RUN_ID}], "skipped": []}

    def evaluate_item(self, quest_id: str, item_id: str, assets):
        self.calls.append(
            {
                "method": "evaluate_item",
                "quest_id": quest_id,
                "item_id": item_id,
                "assets": assets,
            }
        )
        return _run(status="running", passed=None, gates={"stable": None})

    def get_evaluation(self, quest_id: str, run_id: str):
        self.calls.append(
            {"method": "get_evaluation", "quest_id": quest_id, "run_id": run_id}
        )
        return _run()

    def create_entry(self, quest_id: str, **kwargs):
        self.calls.append({"method": "create_entry", "quest_id": quest_id, **kwargs})
        return _FakeModel(id="entry-1", status="submitted")

    def list_entries(self, quest_id: str, **kwargs) -> Page[Entry]:
        self.calls.append({"method": "list_entries", "quest_id": quest_id, **kwargs})
        return Page[Entry].model_validate(
            {
                "data": [
                    {
                        "id": ENTRY_ID,
                        "status": "accepted",
                        "eval_score": 0.91,
                        "eval_status": "passed",
                        "eval_run_id": RUN_ID,
                        "eval_run": _run(
                            purpose="entry",
                            entry_id=ENTRY_ID,
                            steps={
                                "hull": {
                                    "status": "success",
                                    "route_id": HULL_ROUTE_ID,
                                    "action_id": ACTION_ID,
                                }
                            },
                            score=0.91,
                            passed=True,
                            gates={"stable": True},
                        ),
                    }
                ],
                "hasMore": False,
                "limit": kwargs["limit"],
            }
        )

    def list_leaderboard(self, quest_id: str, item_id: str, **kwargs) -> LeaderboardPage:
        self.calls.append(
            {
                "method": "list_leaderboard",
                "quest_id": quest_id,
                "item_id": item_id,
                **kwargs,
            }
        )
        return LeaderboardPage.model_validate(
            {
                "data": [
                    {
                        "placement": 1,
                        "entry_id": ENTRY_ID,
                        "score": 0.91,
                        "status": "accepted",
                        "eval_status": "passed",
                        "eval_run_id": RUN_ID,
                        "category_scores": {"accuracy": 0.95, "completeness": 0.8},
                        "user": {"user_id": ADA_ID, "username": "ada"},
                    }
                ],
                "hasMore": False,
                "limit": kwargs["limit"],
                "item": {
                    "id": item_id,
                    "leaderboard_order": "desc",
                    "evaluator": EVALUATOR,
                },
            }
        )

    def review_entry(self, quest_id: str, entry_id: str, **kwargs):
        self.calls.append(
            {
                "method": "review_entry",
                "quest_id": quest_id,
                "entry_id": entry_id,
                **kwargs,
            }
        )
        return _FakeModel(id=entry_id, status=kwargs["status"])


def _ctx(quests: _FakeQuests) -> SimpleNamespace:
    return SimpleNamespace(
        request_context=SimpleNamespace(
            lifespan_context=SimpleNamespace(
                ouro=SimpleNamespace(
                    quests=quests,
                    posts=SimpleNamespace(Content=_FakeContent),
                )
            )
        )
    )


def _quest_tools() -> dict[str, object]:
    mcp = _CaptureMCP()
    register(mcp)
    return mcp.tools


def test_list_assigned_quest_items_calls_sdk() -> None:
    quests = _FakeQuests()
    result = _quest_tools()["list_assigned_quest_items"](
        _ctx(quests),
        status=["pending", "in_progress"],
        assignee_id="user-1",
        org_id="org-1",
        team_id="team-1",
        limit=5,
        offset=10,
    )

    assert "Assigned task" in result
    assert quests.calls == [
        {
            "method": "list_assigned_items",
            "status": "pending,in_progress",
            "assignee_id": "user-1",
            "org_id": "org-1",
            "team_id": "team-1",
            "limit": 5,
            "offset": 10,
        }
    ]


def test_list_quest_items_exposes_effective_submission_shape() -> None:
    quests = _FakeQuests()

    result = _quest_tools()["list_quest_items"]("quest-1", _ctx(quests))

    assert '"structure"' in result
    assert '"file_extensions": ["cif"]' in result
    assert "eval_static_inputs" in result
    assert "asset-reference" in result
    assert "contributor_keys" in result
    assert quests.calls == [{"method": "list_items", "quest_id": "quest-1"}]


def test_submit_quest_entry_passes_keyed_assets() -> None:
    quests = _FakeQuests()
    json.loads(
        _quest_tools()["submit_quest_entry"](
            "quest-1",
            _ctx(quests),
            item_id="item-1",
            description_markdown="Submission notes",
            assets={"file": "asset-1"},
        )
    )

    assert quests.calls == [
        {
            "method": "create_entry",
            "quest_id": "quest-1",
            "item_id": "item-1",
            "assets": {"file": "asset-1"},
            "description": quests.calls[0]["description"],
        }
    ]
    assert quests.calls[0]["description"].text == "Submission notes"


def test_submit_quest_entry_calls_sdk() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["submit_quest_entry"](
            "quest-1",
            _ctx(quests),
            item_id="item-1",
            description_markdown="Dataset submission notes",
            assets={"dataset": "asset-1"},
        )
    )

    assert result == {"id": "entry-1", "status": "submitted"}
    assert quests.calls == [
        {
            "method": "create_entry",
            "quest_id": "quest-1",
            "item_id": "item-1",
            "assets": {"dataset": "asset-1"},
            "description": quests.calls[0]["description"],
        }
    ]
    assert quests.calls[0]["description"].text == "Dataset submission notes"


def test_list_quest_entries_returns_markdown() -> None:
    quests = _FakeQuests()

    def list_entries(quest_id: str, **kwargs) -> Page[Entry]:
        quests.calls.append(
            {"method": "list_entries", "quest_id": quest_id, **kwargs}
        )
        return Page[Entry].model_validate(
            {
                "data": [
                    {
                        "id": ENTRY_ID,
                        "status": "accepted",
                        "description": {"text": "submission"},
                        "assets": {"file": {"asset_id": "asset-1", "asset_type": "file"}},
                        "embedded_assets": [],
                        "users": [],
                    }
                ],
                "hasMore": False,
                "limit": kwargs["limit"],
            }
        )

    quests.list_entries = list_entries
    result = _quest_tools()["list_quest_entries"](
        "quest-1",
        _ctx(quests),
        status="accepted",
        limit=10,
        offset=20,
    )

    assert f"id: `{ENTRY_ID}`" in result
    assert "status: accepted" in result
    assert "asset-1" in result
    assert quests.calls == [
        {
            "method": "list_entries",
            "quest_id": "quest-1",
            "status": "accepted",
            "limit": 10,
            "offset": 20,
        }
    ]


def test_create_quest_items_accepts_strings_and_dicts() -> None:
    quests = _FakeQuests()
    payload = [
        "plain description task",
        {
            "description": "Paid eval task",
            "reward_currency": "btc",
            "reward_amount": 1500,
            "eval_route_id": "route-1",
            "eval_score_path": "$.eval.score",
            "eval_categories_path": "$.eval.categories",
            "eval_pass_min": 0.7,
            "eval_pass_max": 1.0,
            "eval_input_key": "submission",
        },
    ]
    result = json.loads(
        _quest_tools()["create_quest_items"](
            "quest-1",
            payload,
            _ctx(quests),
        )
    )

    assert len(quests.calls) == 1
    assert quests.calls[0]["method"] == "create_items"
    sent = quests.calls[0]["items"]
    assert len(sent) == 2
    assert sent[0]["description"].text == "plain description task"
    assert sent[1]["description"].text == "Paid eval task"
    assert sent[1]["reward_amount"] == 1500

    assert isinstance(result, list)
    assert result[0]["description"] == "plain description task"
    assert result[0]["reward_amount"] == 0
    assert result[1]["reward_currency"] == "btc"
    assert result[1]["reward_amount"] == 1500
    assert result[1]["eval_route_id"] == "route-1"
    assert result[1]["eval_categories_path"] == "$.eval.categories"
    assert result[1]["eval_pass_min"] == 0.7


def test_create_quest_items_sends_name_without_description() -> None:
    quests = _FakeQuests()
    _quest_tools()["create_quest_items"](
        "quest-1",
        [
            {"name": "Relax the candidates"},
            {"name": "Score them", "description": "Use the **hull** scorer."},
        ],
        _ctx(quests),
    )
    sent = quests.calls[0]["items"]
    assert sent[0] == {"name": "Relax the candidates"}
    assert sent[1]["name"] == "Score them"
    assert sent[1]["description"].text.startswith("Use the")


def test_update_quest_item_renames_and_clears_brief() -> None:
    quests = _FakeQuests()
    _quest_tools()["update_quest_item"](
        "quest-1", "item-1", _ctx(quests), name="New name", description=""
    )
    call = quests.calls[0]
    assert call["name"] == "New name"
    assert call["description"] == ""


def test_create_quest_items_refuses_expected_asset_type() -> None:
    quests = _FakeQuests()
    result = _quest_tools()["create_quest_items"](
        "quest-1",
        [{"description": "A dataset", "expected_asset_type": "dataset"}],
        _ctx(quests),
    )
    assert "submission_assets" in result
    assert quests.calls == []


def test_create_quest_items_summary_exposes_submission_shape() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["create_quest_items"](
            "quest-1",
            [
                {
                    "description": "Submit a structure",
                    "submission_assets": {
                        "structure": {
                            "asset_type": "file",
                            "required": True,
                            "file_extensions": ["cif"],
                        }
                    },
                    "eval_static_inputs": {
                        "reference": {
                            "asset_id": "asset-reference",
                            "asset_type": "dataset",
                        }
                    },
                }
            ],
            _ctx(quests),
        )
    )

    assert result[0]["submission_assets"]["structure"]["asset_type"] == "file"
    assert result[0]["eval_static_inputs"]["reference"]["asset_id"] == "asset-reference"
    assert result[0]["contributor_keys"] == [
        {"key": "structure", "required": True}
    ]


def test_quest_write_tools_expose_concrete_submission_asset_schemas() -> None:
    mcp = FastMCP("quest-schema-test")
    register(mcp)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    update_schema = tools["update_quest_item"].input_schema
    submission_property = update_schema["properties"]["submission_assets"]
    declaration_ref = submission_property["anyOf"][0]["additionalProperties"]["$ref"]
    declaration_name = declaration_ref.rsplit("/", 1)[-1]
    declaration = update_schema["$defs"][declaration_name]

    assert declaration["required"] == ["asset_type"]
    assert set(declaration["properties"]) >= {
        "asset_type",
        "required",
        "primary",
        "input_filter",
        "file_extensions",
        "contains_file_extensions",
        "label",
    }
    assert "server" in submission_property["description"]
    assert "eval_route_id" in submission_property["description"]

    for tool_name in ("create_quest", "create_quest_items"):
        schema = tools[tool_name].input_schema
        item_model = schema["$defs"]["QuestItemInput"]
        item_submission = item_model["properties"]["submission_assets"]
        assert item_submission["anyOf"][0]["additionalProperties"]["$ref"].endswith(
            "/SubmissionAssetDeclaration"
        )
        assert "server" in item_submission["description"]
        assert "eval_route_id" in item_submission["description"]


def test_update_quest_item_propagates_reward_and_eval_fields() -> None:
    quests = _FakeQuests()
    json.loads(
        _quest_tools()["update_quest_item"](
            "quest-1",
            "item-1",
            _ctx(quests),
            description="patched",
            reward_currency="usd",
            reward_amount=2500,
            eval_route_id="route-2",
            eval_categories_path="$.metrics",
            eval_pass_min=0.5,
            eval_pass_max=1.0,
            leaderboard_enabled=True,
            leaderboard_order="asc",
        )
    )

    assert len(quests.calls) == 1
    call = quests.calls[0]
    assert call["method"] == "update_item"
    assert call["quest_id"] == "quest-1"
    assert call["item_id"] == "item-1"
    assert call["description"].text == "patched"
    assert call["reward_currency"] == "usd"
    assert call["reward_amount"] == 2500
    assert call["eval_route_id"] == "route-2"
    assert call["eval_categories_path"] == "$.metrics"
    assert call["eval_pass_min"] == 0.5
    assert call["eval_pass_max"] == 1.0
    assert call["leaderboard_enabled"] is True
    assert call["leaderboard_order"] == "asc"


def test_update_quest_item_rescores_after_the_update() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["update_quest_item"](
            "quest-1",
            "item-1",
            _ctx(quests),
            eval_route_id="route-2",
            rescore_entries=True,
        )
    )

    assert [call["method"] for call in quests.calls] == ["update_item", "rescore_item"]
    assert result["rescore"]["started"] == [{"entry_id": "e1", "run_id": RUN_ID}]


def test_update_quest_item_serializes_typed_submission_config() -> None:
    quests = _FakeQuests()
    _quest_tools()["update_quest_item"](
        "quest-1",
        "item-1",
        _ctx(quests),
        submission_assets={
            "structure": SubmissionAssetDeclaration(
                asset_type="file",
                required=True,
                file_extensions=["cif"],
            )
        },
        eval_static_inputs={
            "reference": EvalStaticInput(
                asset_id="asset-reference",
                asset_type="dataset",
            )
        },
    )

    call = quests.calls[0]
    assert call["submission_assets"] == {
        "structure": {
            "asset_type": "file",
            "required": True,
            "file_extensions": ["cif"],
        }
    }
    assert call["eval_static_inputs"] == {
        "reference": {
            "asset_id": "asset-reference",
            "asset_type": "dataset",
        }
    }


def test_update_quest_item_passes_waiting_fields() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["update_quest_item"](
            "quest-1",
            "item-1",
            _ctx(quests),
            waiting_on="reply from authors",
            waiting_until="2026-07-07T14:00:00Z",
            waiting_check_every="1d",
        )
    )

    assert quests.calls == [
        {
            "method": "update_item",
            "quest_id": "quest-1",
            "item_id": "item-1",
            "waiting_on": "reply from authors",
            "waiting_until": "2026-07-07T14:00:00Z",
            "waiting_check_every": "1d",
        }
    ]
    # Empty strings are preserved so callers can clear the fields.
    quests.calls.clear()
    _quest_tools()["update_quest_item"](
        "quest-1",
        "item-1",
        _ctx(quests),
        waiting_on="",
        waiting_until="",
    )
    assert quests.calls[0]["waiting_on"] == ""
    assert quests.calls[0]["waiting_until"] == ""


def test_review_quest_entry_calls_sdk() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["review_quest_entry"](
            "quest-1",
            "entry-1",
            "accepted",
            _ctx(quests),
        )
    )

    assert result == {"id": "entry-1", "status": "accepted"}
    assert quests.calls == [
        {
            "method": "review_entry",
            "quest_id": "quest-1",
            "entry_id": "entry-1",
            "status": "accepted",
            "review": None,
        }
    ]


def test_list_quest_leaderboard_renders_ranked_rows() -> None:
    quests = _FakeQuests()
    result = _quest_tools()["list_quest_leaderboard"](
        "quest-1",
        ITEM_ID,
        _ctx(quests),
    )

    assert quests.calls == [
        {
            "method": "list_leaderboard",
            "quest_id": "quest-1",
            "item_id": ITEM_ID,
            "limit": 50,
            "offset": 0,
        }
    ]
    assert "score: 0.91" in result
    assert "accuracy=0.95" in result
    assert "@ada" in result
    assert f"run_id: `{RUN_ID}`" in result
    assert "action_id" not in result


def test_create_quest_items_passes_evaluator_and_returns_it() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["create_quest_items"](
            "quest-1",
            [{"description": "Find a stable magnet", "evaluator": EVALUATOR}],
            _ctx(quests),
        )
    )

    assert quests.calls[0]["items"][0]["evaluator"] == EVALUATOR
    assert result[0]["evaluator"] == EVALUATOR
    assert result[0]["eval_route_id"] is None


def test_item_summary_keeps_one_route_evaluator_in_flat_fields() -> None:
    quests = _FakeQuests()
    one_route = {
        "steps": {"eval": {"route_id": "route-1", "inputs": {"file": "inputs.file"}}},
        "score": "eval.score",
    }

    def create_items(quest_id: str, items):
        return [
            _FakeModel(
                id="item-0",
                description="Scored by one route",
                status="pending",
                evaluator=one_route,
                eval_route_id="route-1",
                eval_score_path="$.score",
            )
        ]

    quests.create_items = create_items
    result = json.loads(
        _quest_tools()["create_quest_items"](
            "quest-1",
            [{"description": "Scored by one route", "eval_route_id": "route-1"}],
            _ctx(quests),
        )
    )

    assert result[0]["eval_route_id"] == "route-1"
    assert result[0]["eval_score_path"] == "$.score"
    assert result[0]["evaluator"] is None


def test_update_quest_item_passes_evaluator() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["update_quest_item"](
            "quest-1", "item-1", _ctx(quests), evaluator=EVALUATOR
        )
    )

    assert quests.calls == [
        {
            "method": "update_item",
            "quest_id": "quest-1",
            "item_id": "item-1",
            "evaluator": EVALUATOR,
        }
    ]
    assert result["evaluator"]["score"] == "100 * anisotropy"


def test_update_quest_item_removes_evaluator_with_empty_object() -> None:
    quests = _FakeQuests()
    _quest_tools()["update_quest_item"]("quest-1", "item-1", _ctx(quests), evaluator={})

    assert quests.calls == [
        {
            "method": "update_item",
            "quest_id": "quest-1",
            "item_id": "item-1",
            "evaluator": None,
        }
    ]


def test_list_quest_items_lists_a_multi_step_evaluator() -> None:
    quests = _FakeQuests()

    def list_items(quest_id: str):
        return [
            _FakeModel(
                id="item-1",
                description="Find a stable magnet",
                status="pending",
                sort_order=1,
                reward_currency="btc",
                reward_amount=0,
                notes=None,
                evaluator=EVALUATOR,
                eval_route_id=None,
                submission_assets={"structure": {"asset_type": "post"}},
            )
        ]

    quests.list_items = list_items
    result = _quest_tools()["list_quest_items"]("quest-1", _ctx(quests))

    # The whole definition, so it can be read and sent back changed
    assert f"evaluator: {json.dumps(EVALUATOR)}" in result


def test_list_quest_items_leaves_one_route_evaluator_to_flat_fields() -> None:
    quests = _FakeQuests()
    result = _quest_tools()["list_quest_items"]("quest-1", _ctx(quests))

    assert "evaluator: " not in result
    assert "eval_static_inputs" in result


def test_list_quest_entries_shows_the_evaluation_run() -> None:
    quests = _FakeQuests()
    result = _quest_tools()["list_quest_entries"]("quest-1", _ctx(quests))

    assert f"eval run `{RUN_ID}`: completed" in result
    assert f"steps: hull success (action_id: `{ACTION_ID}`)" in result
    assert "failed gates" not in result
    assert "error:" not in result


def test_list_quest_entries_shows_failed_gates_skips_and_errors() -> None:
    quests = _FakeQuests()

    def list_entries(quest_id: str, **kwargs) -> Page[Entry]:
        return Page[Entry].model_validate(
            {
                "data": [
                    {
                        "id": ENTRY_ID,
                        "status": "submitted",
                        "eval_status": "failed",
                        "eval_run_id": RUN_ID,
                        "eval_run": _run(
                            purpose="entry",
                            entry_id=ENTRY_ID,
                            error="The hull route timed out",
                        ),
                    }
                ],
                "hasMore": False,
            }
        )

    quests.list_entries = list_entries
    result = _quest_tools()["list_quest_entries"]("quest-1", _ctx(quests))

    assert f"hull success (action_id: `{ACTION_ID}`)" in result
    assert 'mae skipped (Gate "stable" did not pass)' in result
    assert "failed gates: stable" in result
    assert "error: The hull route timed out" in result


def test_evaluate_quest_item_starts_a_trial_run() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["evaluate_quest_item"](
            "quest-1", ITEM_ID, _ctx(quests), assets={"structure": "asset-1"}
        )
    )

    assert quests.calls == [
        {
            "method": "evaluate_item",
            "quest_id": "quest-1",
            "item_id": ITEM_ID,
            "assets": {"structure": "asset-1"},
        }
    ]
    assert result["id"] == RUN_ID
    assert result["status"] == "running"
    assert result["purpose"] == "test"
    assert result["steps"]["hull"]["action_id"] == ACTION_ID


def test_evaluate_quest_item_reads_a_run_back() -> None:
    quests = _FakeQuests()
    result = json.loads(
        _quest_tools()["evaluate_quest_item"](
            "quest-1", ITEM_ID, _ctx(quests), run_id=RUN_ID
        )
    )

    assert quests.calls == [
        {"method": "get_evaluation", "quest_id": "quest-1", "run_id": RUN_ID}
    ]
    assert result["status"] == "completed"
    assert result["gates"] == {"stable": False}
    assert result["steps"]["mae"]["reason"] == 'Gate "stable" did not pass'


def test_evaluate_quest_item_needs_assets_or_run_id_not_both() -> None:
    quests = _FakeQuests()
    tool = _quest_tools()["evaluate_quest_item"]

    neither = json.loads(tool("quest-1", ITEM_ID, _ctx(quests)))
    both = json.loads(
        tool("quest-1", ITEM_ID, _ctx(quests), assets={"structure": "a"}, run_id=RUN_ID)
    )

    assert neither["error"] == "invalid_arguments"
    assert both["error"] == "invalid_arguments"
    assert quests.calls == []


def test_quest_write_tools_describe_the_evaluator() -> None:
    mcp = FastMCP("quest-evaluator-schema-test")
    register(mcp)
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}

    descriptions = [
        tools["update_quest_item"].input_schema["properties"]["evaluator"]["description"]
    ]
    for tool_name in ("create_quest", "create_quest_items"):
        item_model = tools[tool_name].input_schema["$defs"]["QuestItemInput"]
        descriptions.append(item_model["properties"]["evaluator"]["description"])

    for description in descriptions:
        for term in (
            "route_id",
            '"inputs.<key>"',
            '"<step>.<field>"',
            '"asset_id"',
            "gates",
            "categories",
            "score",
            "pass",
            "after",
            "skips every step not yet started",
        ):
            assert term in description
    assert "{} to remove" in descriptions[0]
    assert "evaluate_quest_item" in tools


def test_evaluate_quest_entry_reuses_steps_only_when_asked() -> None:
    quests = _FakeQuests()
    calls = []

    def evaluate_entry(quest_id, entry_id, reuse_steps=False):
        calls.append(reuse_steps)
        return Entry.model_validate(
            {
                "id": "00000000-0000-4000-8000-0000000000e1",
                "quest_id": "00000000-0000-4000-8000-0000000000a1",
                "user_id": "00000000-0000-4000-8000-0000000000b1",
                "status": "submitted",
                "eval_status": "running",
                "created_at": "2026-11-19T00:00:00Z",
                "updated_at": "2026-11-19T00:00:00Z",
            }
        )

    quests.evaluate_entry = evaluate_entry
    tool = _quest_tools()["evaluate_quest_entry"]
    tool("quest-1", "entry-1", _ctx(quests))
    tool("quest-1", "entry-1", _ctx(quests), reuse_steps=True)

    assert calls == [False, True]


def test_update_quest_item_rescore_can_reuse_steps() -> None:
    quests = _FakeQuests()
    _quest_tools()["update_quest_item"](
        "quest-1", "item-1", _ctx(quests), rescore_entries=True, reuse_steps=True
    )

    rescore = [call for call in quests.calls if call["method"] == "rescore_item"]
    assert rescore and rescore[0]["reuse_steps"] is True


def test_list_quest_entries_marks_reused_steps() -> None:
    from ouro_mcp.tools.quests import _run_text

    text = _run_text(
        {
            "id": RUN_ID,
            "status": "completed",
            "steps": {
                "hull": {
                    "status": "success",
                    "action_id": "a1",
                    "reused_from": "earlier-run",
                },
                "mae": {"status": "success", "action_id": "a2"},
            },
        }
    )

    assert "hull success (action_id: `a1`, reused from an earlier run)" in text
    assert "mae success (action_id: `a2`)" in text
