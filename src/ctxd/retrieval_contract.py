"""Versioned, runtime-neutral retrieval guidance shared by ctxd surfaces."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files
from typing import Any, Literal

Surface = Literal["mcp", "cli"]


@lru_cache(maxsize=1)
def load_retrieval_contract() -> dict[str, Any]:
    resource = files("ctxd").joinpath("retrieval_contract.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def retrieval_contract_version() -> str:
    return str(load_retrieval_contract()["version"])


def retrieval_defaults() -> dict[str, int]:
    return dict(load_retrieval_contract()["defaults"])


def tool_description(name: Literal["search", "grep"]) -> str:
    return str(load_retrieval_contract()["tool_descriptions"][name])


def render_retrieval_instructions(surface: Surface) -> str:
    contract = load_retrieval_contract()
    defaults = contract["defaults"]
    mechanics = contract["surfaces"][surface]
    rules = "\n".join(
        f"{index}. {rule}" for index, rule in enumerate(contract["core_rules"], 1)
    )
    examples = "\n".join(f"- `{example}`" for example in mechanics["examples"])
    return f"""# ctxd retrieval contract

Contract version: `{contract["version"]}`

{rules}

Default search policy: limit={defaults["search_limit"]},
excerpt_bytes={defaults["excerpt_bytes"]}, excerpt_limit={defaults["excerpt_limit"]}.
Use no more than {defaults["focused_follow_up_limit"]} focused follow-up searches.

## {surface.upper()} mechanics

{mechanics["summary"]}

{examples}
"""


def render_skill() -> str:
    contract = load_retrieval_contract()
    skill = contract["skill"]
    core = render_retrieval_instructions("mcp").split("## MCP mechanics", 1)[0].rstrip()
    mcp = contract["surfaces"]["mcp"]
    cli = contract["surfaces"]["cli"]

    def section(name: str, details: dict[str, Any]) -> str:
        examples = "\n".join(f"- `{example}`" for example in details["examples"])
        return f"## {name}\n\n{details['summary']}\n\n{examples}"

    return (
        "---\n"
        f"name: {skill['name']}\n"
        f"description: {skill['description']}\n"
        "---\n\n"
        f"{core}\n\n"
        f"{section('MCP mechanics', mcp)}\n\n"
        f"{section('CLI mechanics', cli)}\n"
    )
