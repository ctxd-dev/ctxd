import json
from pathlib import Path

from ctxd.cli import _build_parser
from ctxd.mcp_server import tool_descriptions
from ctxd.retrieval_contract import (
    load_retrieval_contract,
    render_retrieval_instructions,
    render_skill,
    retrieval_contract_version,
    retrieval_defaults,
    tool_description,
)

ROOT = Path(__file__).parents[1]


def _cli_files_parser(command: str):
    root = _build_parser()
    commands = next(
        action for action in root._actions if action.dest == "command"
    ).choices
    files = commands["files"]
    files_commands = next(
        action for action in files._actions if action.dest == "files_command"
    ).choices
    return files_commands[command]


def test_contract_is_versioned_and_packaged() -> None:
    contract = load_retrieval_contract()
    assert contract["schema_version"] == 1
    assert retrieval_contract_version() == "ctxd-retrieval-v10"
    assert contract["core_rules"]
    assert (
        json.loads((ROOT / "src" / "ctxd" / "retrieval_contract.json").read_text())
        == contract
    )


def test_checked_in_skill_is_generated_from_contract() -> None:
    assert (
        ROOT / "skills" / "ctxd-retrieval" / "SKILL.md"
    ).read_text() == render_skill()


def test_mcp_and_cli_share_descriptions_and_defaults() -> None:
    defaults = retrieval_defaults()
    assert defaults["tool_call_limit"] == 30
    mcp = {tool["name"]: tool for tool in tool_descriptions()}
    cli_search = _cli_files_parser("search")
    cli_grep = _cli_files_parser("grep")

    assert mcp["search"]["description"] == tool_description("search")
    assert mcp["grep"]["description"] == tool_description("grep")
    assert cli_search.description == tool_description("search")
    assert cli_grep.description == tool_description("grep")
    properties = mcp["search"]["inputSchema"]["properties"]
    assert properties["limit"]["default"] == defaults["search_limit"]
    assert properties["excerpt_bytes"]["default"] == defaults["excerpt_bytes"]
    assert properties["excerpt_limit"]["default"] == defaults["excerpt_limit"]


def test_surface_rendering_reuses_identical_core_rules() -> None:
    mcp = render_retrieval_instructions("mcp")
    cli = render_retrieval_instructions("cli")
    for rule in load_retrieval_contract()["core_rules"]:
        assert rule in mcp
        assert rule in cli
    assert "ctxd files search" not in mcp
    assert "ctxd files search" in cli
