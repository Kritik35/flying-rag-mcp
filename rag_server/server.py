from __future__ import annotations
import asyncio
import json
import logging
import re
import sys
from pathlib import Path, PureWindowsPath

sys.path.insert(0, str(Path(__file__).parent.parent))

import mcp.types as types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from rag_server.tools import (
    get_tool_definitions, search_documents, list_indexed, reindex_path,
    graph_neighbors, search_rules, reindex_status, extract_structured_values,
    locate_quote,
    search_drawings, sum_table_values, get_table, find_occurrences
)

app = Server("flying-rag")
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
            return "internal_error"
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
        elif key in {"error", "exception", "traceback"}:
            # Only an actual diagnostic gets replaced. Rewriting an empty value
            # invents a failure: the retrieval trace carries `error: ""` on a
            # healthy search, and every one of them reached the client as
            # `internal_error`.
            safe[key] = "internal_error" if item else item
        else:
            safe[key] = _safe_result(item, key=key, diagnostic=local_diagnostic)
    return safe


IMPORT_WAIT_SECONDS = 600


def _dispatch(name: str, arguments: dict):
    from rag_server import startup
    if not startup.wait_for_imports(IMPORT_WAIT_SECONDS):
        print(f"[mcp] warmup imports still running after {IMPORT_WAIT_SECONDS} s; "
              f"calling {name} anyway", file=sys.stderr)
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
            alpha=float(arguments.get("alpha", 0.7)),
            use_cache=bool(arguments.get("use_cache", True)),
            debug=bool(arguments.get("debug", False)),
            include_visual=bool(arguments.get("include_visual", False)),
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
    elif name == "find_occurrences":
        return find_occurrences(
            text=arguments["text"],
            folder_filter=arguments.get("folder_filter"),
            dataset=arguments.get("dataset"),
            limit=int(arguments.get("limit", 50)),
            offset=int(arguments.get("offset", 0)),
        )
    elif name == "get_table":
        return get_table(
            source_like=arguments["source_like"],
            section=arguments.get("section"),
            subject=arguments.get("subject"),
            group_by=arguments.get("group_by"),
            max_rows=int(arguments.get("max_rows", 200)),
            dataset=arguments.get("dataset"),
            table=int(arguments.get("table", 1)),
            offset=int(arguments.get("offset", 0)),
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
        return {"error": f"Unknown tool: {name}"}


@app.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name=d["name"],
            description=d["description"],
            inputSchema=d["inputSchema"],
        )
        for d in get_tool_definitions()
    ]


@app.call_tool()
async def handle_call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    try:
        result = await asyncio.to_thread(_dispatch, name, arguments)
    except Exception:
        logger.exception("MCP tool failed: %s", name)
        result = {"error": "internal_error"}

    result = _safe_result(result)

    return [
        types.TextContent(
            type="text",
            text=json.dumps(result, ensure_ascii=False, indent=2),
        )
    ]


async def run():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())
