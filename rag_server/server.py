from __future__ import annotations
import asyncio
import inspect
import json
import logging
import re
import sys
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).parent.parent))

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server
from jsonschema.validators import validator_for

from rag_server.tools import (
    get_tool_definitions, search_documents, list_indexed, reindex_path,
    graph_neighbors, search_rules, reindex_status, extract_structured_values,
    locate_quote,
    search_drawings, sum_table_values, get_table, enabled_tool_definitions
)

# Eagerly import retrieval dependencies to avoid import locks in asyncio worker threads
import embedder.client
import storage.vector_store
import storage.semantic_cache
import storage.metadata_db
import rag_server.query_planner
import rag_server.retrieval_quality
import rag_server.rerank_policy
import rag_server.named_norms
import rag_server.query_router
import storage.source_focus
import rag_server.norm_resolver


logger = logging.getLogger(__name__)
# A POSIX path starts a token and its first component touches the slash.
# Slashes inside a designation (or between operands) are document content.
_ABS_PATH_RE = re.compile(
    r"""(?:(?<!\w)[A-Za-z]:[\\/]|(?<!\\)\\\\(?=[^\\\s])|(?<![\w./\\-])/(?![/\s]))"""
    r"""(?:[^\\/"'\r\n,{}\[\]]+(?<!\s)[\\/](?!\s))*"""
    r"""[^\\/"'\r\n,{}\[\]]*?\.[A-Za-z0-9]{1,12}(?:\.[A-Za-z0-9_-]+)*"""
)
# Directory-only references have no extension to mark their end. Limit
# POSIX detection to service/home roots and stop at enclosing punctuation.
_DIRECTORY_RE = re.compile(
    r"""(?:(?<!\w)[A-Za-z]:[\\/]|(?<!\\)\\\\|(?<![\w./\\-])/(?:home|Users|root|tmp|var|etc|opt|srv|run|mnt|private)/)"""
    r"""[^\r\n,;(){}\[\]"']+"""
)
_URL_USERINFO_RE = re.compile(r"(https?://)[^/\s@?#]+@", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"']+", re.IGNORECASE)
_LOCAL_PATH_PREFIX_RE = re.compile(
    r"(?:(?<!\w)[A-Za-z]:[\\/]|\\\\|(?:^|\s)/(?![/\s]))"
)
_SECRET_KEYS = {"authorization", "password", "api_key", "access_token", "refresh_token",
                "token", "admin_token", "read_token", "client_secret", "secret"}
_CREDENTIAL_RE = re.compile(
    r"""(\bBearer[ \t]+|\b(?:api[_-]?key|password|(?:access_|refresh_|admin_|read_)?token|client_secret)[ \t]*[=:][ \t]*)"""
    r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s,;'"&<>()]+)""", re.IGNORECASE,
)
_DIAGNOSTIC_KEYS = {"message", "error", "detail", "debug"}


def _contains_local_path(value: str) -> bool:
    without_urls = _URL_RE.sub("", value)
    return bool(_LOCAL_PATH_PREFIX_RE.search(without_urls))


def _redact_diagnostic(value: str) -> str:
    """Keep what went wrong, drop where it happened.

    The agent can only correct a call it understands: "Table not found: ОВ3"
    and "label is required" are the whole fix. Paths and secrets come out;
    if anything that still looks like a local path survives the redaction,
    the message fails closed as `internal_error`.
    """
    value = _CREDENTIAL_RE.sub(r"\1[redacted-secret]", value)
    value = _URL_USERINFO_RE.sub(r"\1[redacted-secret]@", value)
    value = _ABS_PATH_RE.sub("[redacted-path]", value)
    value = _DIRECTORY_RE.sub("[redacted-path]", value)
    if _contains_local_path(value):
        return "internal_error"
    return value


# One shape for every failure the agent receives, the same as blocked_result:
# a readable `error`, a stable `error_code`, `status` and the `action` that
# clears it.
def _error_result(error_code: str, error: str, action: str) -> dict:
    return {"error": error, "error_code": error_code, "status": "error", "action": action}


def _unknown_tool_result(name: str) -> dict:
    return _error_result(
        "unknown_tool", f"Unknown tool: {name}",
        "Call tools/list and use one of the listed tool names.",
    )


def _exception_result(exc: BaseException) -> dict:
    """A tool raised: say which argument or which failure, never the traceback."""
    if isinstance(exc, KeyError) and exc.args:
        argument = str(exc.args[0])
        return _error_result(
            "missing_argument", f"Missing required argument: {argument}",
            f"Pass '{argument}' and call the tool again.",
        )
    if isinstance(exc, (ValueError, TypeError)):
        return _error_result(
            "invalid_argument", f"Invalid argument: {exc}",
            "Fix the argument value named in the error and call the tool again.",
        )
    detail = str(exc).strip()
    text = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
    return _error_result(
        "tool_failed", text,
        "Retry once. If it fails again, tell the user the error text; the operator log has the details.",
    )


def _is_error_result(result) -> bool:
    """Whether a tool's payload is a failure the agent has to act on.

    Only the top level counts: a retrieval trace may carry `error: ""`, and a
    reindex job listing may carry failed jobs, and neither is a failed call.
    """
    if isinstance(result, list):
        return (
            len(result) == 1 and isinstance(result[0], dict)
            and bool(result[0].get("error"))
        )
    if not isinstance(result, dict):
        return False
    if result.get("status") in {"error", "blocked"}:
        return True
    debug = result.get("debug")
    if isinstance(debug, dict) and debug.get("status") == "blocked":
        return True
    return bool(result.get("error"))


def _safe_result(value, key: str | None = None, diagnostic: bool = False):
    """Remove filesystem details and raw exception text from MCP payloads."""
    if isinstance(value, list):
        return [_safe_result(item, key=key, diagnostic=diagnostic) for item in value]
    if isinstance(value, str):
        value = _CREDENTIAL_RE.sub(r"\1[redacted-secret]", value)
        value = _URL_USERINFO_RE.sub(r"\1[redacted-secret]@", value)
        if key in {"path", "source_path"}:
            return PureWindowsPath(value).name if diagnostic else value
        if key == "designations" and (PureWindowsPath(value).is_absolute() or value.startswith("/")):
            return PureWindowsPath(value).name
        if isinstance(key, str) and key.endswith("_path") and value:
            return "[redacted-path]"
        if diagnostic and key in _DIAGNOSTIC_KEYS and _contains_local_path(value):
            return _redact_diagnostic(value)
        value = _ABS_PATH_RE.sub("[redacted-path]", value)
        return _DIRECTORY_RE.sub("[redacted-path]", value)
    if not isinstance(value, dict):
        return value
    local_diagnostic = diagnostic or bool(value.get("error")) or value.get("status") in {
        "error", "failed", "partial"
    }
    safe = {}
    for key, item in value.items():
        if key in {"log_path", "err_path"} and isinstance(item, str):
            # Reindex job receipts expose log files to their caller. Diagnostic
            # payloads may only expose the basename, even inside a job.
            if local_diagnostic:
                safe[key] = _safe_result(item, key="path", diagnostic=True)
            elif value.get("job_id") and value.get("pid"):
                safe[key] = _safe_result(item, key="path")
            else:
                safe[key] = "[redacted-path]" if item else item
        elif isinstance(key, str) and key.casefold().replace("-", "_") in _SECRET_KEYS and item:
            safe[key] = "[redacted-secret]"
        elif key == "traceback":
            safe[key] = "internal_error" if item else item
        elif key in {"error", "exception"}:
            # An empty value stays empty: the retrieval trace carries
            # `error: ""` on a healthy search. A real message keeps its text,
            # with paths and secrets taken out.
            if isinstance(item, str):
                safe[key] = _redact_diagnostic(item) if item else item
            elif item:
                safe[key] = _safe_result(item, key=key, diagnostic=True)
            else:
                safe[key] = item
        else:
            safe[key] = _safe_result(item, key=key, diagnostic=local_diagnostic)
    return safe


def _admin_tool_allowed(name: str) -> bool:
    from rag_server.tools import tool_listed
    if tool_listed(name):
        return True
    from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX
    return bool(PERSISTENT_MODE_CTX.get()) and AUTH_ROLE_CTX.get() == "admin"


def _dispatch(name: str, arguments: dict):
    from rag_server.tools import ADMIN_TOOLS
    if name in ADMIN_TOOLS and not _admin_tool_allowed(name):
        return _error_result(
            "tool_not_enabled", f"Tool '{name}' is not enabled on this server.",
            "Use the listed tools. The operator can set mcp.tool_set: full in config.yaml.",
        )
    if name == "search_documents":
        # rerank: pass None through (auto mode); coerce only explicit bools
        rerank = arguments.get("rerank")
        if rerank is not None:
            rerank = bool(rerank)
        return search_documents(
            query=arguments["query"],
            folder_filter=arguments.get("folder_filter"),
            top_k=int(arguments.get("top_k", 5)),
            dataset=arguments.get("dataset"),
            rerank=rerank,
            alpha=float(arguments["alpha"]) if "alpha" in arguments else None,
            use_cache=bool(arguments.get("use_cache", True)),
            debug=bool(arguments.get("debug", False)),
            include_visual=bool(arguments.get("include_visual", False)),
            detail=str(arguments.get("detail", "brief")),
        )
    elif name == "extract_structured_values":
        return extract_structured_values(
            label=arguments["label"],
            source_like=arguments.get("source_like"),
            limit=int(arguments.get("limit", 500)),
            max_rows=int(arguments.get("max_rows", 50)),
        )
    elif name == "search_drawings":
        return search_drawings(
            query=arguments["query"],
            top_k=int(arguments.get("top_k", 5)),
            folder_filter=arguments.get("folder_filter"),
            dataset=arguments.get("dataset"),
        )
    elif name == "sum_table_values":
        return sum_table_values(
            subject=arguments["subject"],
            source_like=arguments.get("source_like"),
            field=arguments.get("field"),
            op=arguments.get("op", "sum"),
            dataset=arguments.get("dataset"),
        )
    elif name == "get_table":
        return get_table(
            source_like=arguments["source_like"],
            section=arguments.get("section"),
            subject=arguments.get("subject"),
            group_by=arguments.get("group_by"),
            max_rows=int(arguments.get("max_rows", 200)),
            dataset=arguments.get("dataset"),
        )
    elif name == "search_rules":
        return search_rules(
            query=arguments["query"],
            subject=arguments.get("subject"),
            parameter=arguments.get("parameter"),
            limit=int(arguments.get("limit", 10)),
        )
    elif name == "list_indexed":
        return list_indexed(
            folder_filter=arguments.get("folder_filter"),
            limit=int(arguments.get("limit", 50)),
            dataset=arguments.get("dataset"),
        )
    elif name == "locate_quote":
        return locate_quote(
            quote=arguments.get("quote", ""),
            source_path=arguments.get("source_path", "") or "",
            file_name=arguments.get("file_name", "") or "",
        )
    elif name == "graph_neighbors":
        return graph_neighbors(
            doc_id=arguments["doc_id"],
            top_k=int(arguments.get("top_k", 5)),
        )
    elif name == "reindex_path":
        from rag_server.security import AUTH_ROLE_CTX, PERSISTENT_MODE_CTX, SERVICE_MUTATIONS_CTX
        if PERSISTENT_MODE_CTX.get():
            if not SERVICE_MUTATIONS_CTX.get():
                return {**_error_result(
                    "mutations_disabled", "Mutations disabled by persistent service policy.",
                    "Use the read-only tools; reindexing is turned off on this server.",
                ), "message": "Mutations disabled by persistent service policy."}
            if AUTH_ROLE_CTX.get() != "admin":
                return {**_error_result(
                    "forbidden", "Forbidden: read token cannot invoke mutating tool 'reindex_path'.",
                    "Reindexing needs the admin token; ask the operator to run it.",
                ), "message": "Forbidden: read token cannot invoke mutating tool 'reindex_path'."}
        return reindex_path(
            path=arguments["path"],
            force=bool(arguments.get("force", False)),
            use_cache=bool(arguments.get("use_cache", True)),
        )
    elif name == "reindex_status":
        return reindex_status(
            job_id=arguments.get("job_id"),
            limit=int(arguments.get("limit", 20)),
        )
    else:
        return _unknown_tool_result(name)


_definitions = get_tool_definitions()
_input_schemas = {item["name"]: item["inputSchema"] for item in _definitions}
_validators = {name: validator_for(schema)(schema) for name, schema in _input_schemas.items()}


async def handle_list_tools(ctx, params):
    from rag_server.tools import enabled_tool_definitions
    return types.ListToolsResult(
        tools=[types.Tool.model_validate(item) for item in enabled_tool_definitions()])


async def _execute_call_tool(name: str, arguments: dict) -> dict:
    try:
        result = await asyncio.to_thread(_dispatch, name, arguments)
    except Exception as exc:
        logger.exception("MCP tool failed: %s", name)
        result = _exception_result(exc)
    return _safe_result(result)


async def handle_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    result = await _execute_call_tool(name, arguments or {})
    return [
        types.TextContent(
            type="text",
            text=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        )
    ]


async def handle_v2_call_tool(ctx, params):
    name = params.name
    arguments = params.arguments or {}
    validator = _validators.get(name)
    if validator is not None:
        error = next(validator.iter_errors(arguments), None)
        if error is not None:
            category = {"required": "missing required argument", "type": "incorrect argument type",
                        "enum": "unsupported value"}.get(error.validator, "invalid arguments")
            return types.CallToolResult(is_error=True, content=[
                types.TextContent(type="text", text=f"Input validation error: {category}")
            ])
    result = await _execute_call_tool(name, arguments)
    return types.CallToolResult(is_error=_is_error_result(result), content=[
        types.TextContent(type="text", text=json.dumps(result, ensure_ascii=False, separators=(",", ":")))
    ])


if "on_list_tools" in inspect.signature(Server.__init__).parameters:
    app = Server(
        "flying-rag", on_list_tools=handle_list_tools, on_call_tool=handle_v2_call_tool,
        get_tool_input_schema=_input_schemas.get,
    )
else:
    app = Server("flying-rag")

    @app.list_tools()
    async def _legacy_list_tools() -> list[types.Tool]:
        from rag_server.tools import enabled_tool_definitions
        return [
            types.Tool(name=d["name"], description=d["description"], inputSchema=d["inputSchema"])
            for d in enabled_tool_definitions()
        ]

    @app.call_tool()
    async def _legacy_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
        return await handle_call_tool(name, arguments or {})


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    asyncio.run(run())
