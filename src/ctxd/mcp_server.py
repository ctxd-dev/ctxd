"""Local stdio MCP adapter for ctxfs."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import Any, TextIO

from ctxd.ctxfs_client import CtxfsClient

PROTOCOL_VERSION = "2025-06-18"

TOOLS = [
    (
        "ls",
        "List a ctxfs directory",
        {"path": {"type": "string"}, "limit": {"type": "integer", "minimum": 1}},
        [],
    ),
    (
        "tree",
        "List a bounded ctxfs tree",
        {
            "prefix": {"type": "string"},
            "depth": {"type": "integer", "minimum": 0},
            "limit": {"type": "integer", "minimum": 1},
        },
        [],
    ),
    (
        "glob",
        "Match ctxfs paths",
        {
            "pattern": {"type": "string"},
            "prefix": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1},
        },
        ["pattern"],
    ),
    ("stat", "Read ctxfs path metadata", {"path": {"type": "string"}}, ["path"]),
    (
        "read",
        "Read a ctxfs file",
        {"path": {"type": "string"}, "max_bytes": {"type": "integer", "minimum": 1}},
        ["path"],
    ),
    (
        "read_lines",
        "Read a ctxfs line range",
        {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        ["path", "start_line", "end_line"],
    ),
    (
        "grep",
        (
            "Search ctxfs file contents using ripgrep regular-expression syntax. "
            "Results are ordered by path and line. Retrieval method: (1) inspect "
            "tracked roots with the tree tool using prefix=local-files and "
            "depth=1, (2) select the relevant canonical local-files/<ROOT_ID> "
            "path returned by the tree tool, (3) reuse that exact path as the "
            "grep prefix, and "
            "(4) broaden the prefix only when the scoped search does not find "
            "enough context. "
            "Transport continuations are handled automatically within one "
            "timeout budget. On timeout, collected matches and next_cursor are "
            "returned; resume with the same pattern and prefix plus that cursor. "
            "Every returned match is a locator, not answer evidence: read at least "
            "one exact returned path after grep before using its content. "
            "If the same page times out again, narrow the prefix or pattern and retry."
        ),
        {
            "pattern": {"type": "string"},
            "prefix": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1},
            "timeout_seconds": {"type": "number", "minimum": 0.1, "maximum": 60.0},
            "cursor": {"type": "string"},
        },
        ["pattern"],
    ),
    (
        "search",
        (
            "Search authorized ctxfs documents by natural-language lexical relevance. "
            "The query planner selects corpus-rare terms, reranks a broad candidate "
            "pool for term coverage, title matches, and phrase proximity, and returns "
            "bounded evidence previews. Read hits whose recommended_action is read. "
            "When next_offset is present and the first page lacks decisive evidence, "
            "request the next page with the same query, prefix, and index_revision. "
            "For multi-part questions, track each requested fact and make a focused "
            "indexed query for unresolved entities or qualifiers after paging. "
            "For lists, diversify reads across documents and relevant prefixes. "
            "If candidate_pool_stopped_by=limit, make a more focused query for any "
            "unresolved part instead of treating absence as proof. "
            "Pass excerpt_bytes=0 and excerpt_limit=0 for metadata-only results. "
            "Use index_revision on later pages so a "
            "concurrent update cannot silently reorder pagination. Raw grep remains "
            "available for exact regular-expression matching."
        ),
        {
            "query": {"type": "string", "minLength": 1, "maxLength": 4096},
            "prefix": {"type": "string"},
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "default": 20,
            },
            "offset": {"type": "integer", "minimum": 0},
            "index_revision": {"type": "integer", "minimum": 0},
            "excerpt_bytes": {
                "type": "integer",
                "minimum": 0,
                "maximum": 8192,
                "default": 1200,
            },
            "excerpt_limit": {
                "type": "integer",
                "minimum": 0,
                "maximum": 50,
                "default": 8,
            },
        },
        ["query"],
    ),
]


def tool_descriptions() -> list[dict[str, Any]]:
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": required,
                "additionalProperties": False,
            },
        }
        for name, description, properties, required in TOOLS
    ]


ToolExecutor = Callable[[str, dict[str, Any]], dict[str, Any]]


def handle_message(
    message: dict[str, Any], execute_tool: ToolExecutor
) -> dict[str, Any] | None:
    request_id = message.get("id")
    method = message.get("method")
    if request_id is None:
        return None
    if method == "initialize":
        return _result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ctxd-local-ctxfs", "version": "0.1.0"},
            },
        )
    if method == "ping":
        return _result(request_id, {})
    if method == "tools/list":
        return _result(request_id, {"tools": tool_descriptions()})
    if method == "tools/call":
        params = message.get("params") or {}
        try:
            payload = execute_tool(params.get("name"), params.get("arguments") or {})
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": json.dumps(payload)}],
                    "structuredContent": payload,
                },
            )
        except Exception as exc:
            return _result(
                request_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
    return _error(request_id, -32601, f"Method not found: {method}")


def execute_client_tool(
    client: CtxfsClient, name: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    files = client.files
    if name == "ls":
        value = files.ls(arguments.get("path", ""), limit=arguments.get("limit"))
    elif name == "tree":
        value = files.tree(
            arguments.get("prefix", ""),
            depth=arguments.get("depth"),
            limit=arguments.get("limit", 20),
        )
    elif name == "glob":
        value = files.glob(
            arguments["pattern"],
            prefix=arguments.get("prefix", ""),
            limit=arguments.get("limit"),
        )
    elif name == "stat":
        value = files.stat(arguments["path"])
    elif name == "read":
        value = files.read(arguments["path"], max_bytes=arguments.get("max_bytes"))
    elif name == "read_lines":
        value = files.read_lines(
            arguments["path"],
            start_line=arguments["start_line"],
            end_line=arguments["end_line"],
        )
    elif name == "grep":
        value = files.grep(
            arguments["pattern"],
            prefix=arguments.get("prefix", ""),
            limit=arguments.get("limit"),
            timeout_seconds=arguments.get("timeout_seconds"),
            cursor=arguments.get("cursor"),
        )
    elif name == "search":
        value = files.search(
            arguments["query"],
            prefix=arguments.get("prefix", ""),
            limit=arguments.get("limit"),
            offset=arguments.get("offset", 0),
            index_revision=arguments.get("index_revision"),
            excerpt_bytes=arguments.get("excerpt_bytes", 1200),
            excerpt_limit=arguments.get("excerpt_limit", 8),
        )
    else:
        raise ValueError(f"Unknown ctxfs tool: {name}")
    payload = value.model_dump(mode="json", exclude_none=name == "search")
    if name == "grep":
        for key in ("next_cursor", "continuation_required", "continuation_hint"):
            if payload.get(key) is None:
                payload.pop(key, None)
    return payload


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def serve(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
    client = CtxfsClient()
    for line in stdin:
        try:
            message = json.loads(line)
            response = handle_message(
                message,
                lambda name, arguments: execute_client_tool(client, name, arguments),
            )
        except Exception as exc:
            response = _error(None, -32700, f"Parse error: {exc}")
        if response is not None:
            stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            stdout.flush()


def main() -> int:
    serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
