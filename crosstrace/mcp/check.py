"""`crosstrace mcp-check <server command>`: read an MCP server's tool list and say which tools a client may safely resend.

It starts the server, asks it for `tools/list`, and stops. It never calls a tool, so nothing is written. What it reads is what the server says
about itself (`readOnlyHint`, `idempotentHint`) plus the tool's name and input schema; those are claims and guesses, not a measurement of what the
tool does. The measured test (a reply lost after a write) is `crosstrace test` with the MCP wrapper.

A client that does not know whether a call ran (connection lost, reply cut) may resend it only when the tool is marked readOnlyHint or
idempotentHint. Everything else is a write that a resend could run twice.
"""
import asyncio
import json
import os
import sys

from crosstrace.mcp.ledger import guess

KEY_NAMES = ("idempotency", "idempotent", "request_id", "requestid", "client_token", "clienttoken", "dedup", "nonce", "operation_id")

SAFE, WRITE_KEYED, WRITE, CONFLICT, UNMARKED_READ = "safe_to_resend", "write_with_key", "write", "check_marking", "could_mark_read_only"
ORDER = {CONFLICT: 0, WRITE: 1, WRITE_KEYED: 2, UNMARKED_READ: 3, SAFE: 4}
LABEL = {
    SAFE: "ok: marked safe to resend",
    WRITE_KEYED: "write, takes a key: a repeat with the same key can be ignored",
    WRITE: "write, no key: a client must not resend it when the outcome is unknown",
    CONFLICT: "CHECK: marked read-only, but the name says it changes something",
    UNMARKED_READ: "could be marked readOnlyHint: true so clients can retry it safely",
}


def _hint(annotations, name):
    v = (annotations or {}).get(name)
    return v if isinstance(v, bool) else None


def _key_param(schema):
    props = ((schema or {}).get("properties") or {}) if isinstance(schema, dict) else {}
    return next((p for p in props if any(k in p.lower().replace("-", "_") for k in KEY_NAMES)), None)


def classify(tool):
    """One tool dict (as in tools/list) -> a finding. Pure: no network, no server."""
    name = tool.get("name") or "?"
    ann = tool.get("annotations") or {}
    read_only, idempotent = _hint(ann, "readOnlyHint"), _hint(ann, "idempotentHint")
    says_write = guess(name)                                           # True / False / None (a guess from the name)
    key = _key_param(tool.get("inputSchema"))
    if read_only is True and says_write is True:
        status = CONFLICT
    elif read_only is True or idempotent is True:
        status = SAFE
    elif read_only is False or says_write is True:
        status = WRITE_KEYED if key else WRITE
    elif says_write is False:
        status = UNMARKED_READ
    else:
        status = WRITE_KEYED if key else WRITE                         # unknown: treat as a write, the safe way round for a client
    return {"name": name, "status": status, "readOnlyHint": read_only, "idempotentHint": idempotent, "key_param": key,
            "name_says_write": says_write, "has_annotations": bool(ann)}


def lint(tools):
    findings = sorted((classify(t) for t in tools), key=lambda f: (ORDER[f["status"]], f["name"]))
    counts = {}
    for f in findings:
        counts[f["status"]] = counts.get(f["status"], 0) + 1
    return {"tools": findings, "counts": counts, "total": len(findings),
            "without_annotations": sum(not f["has_annotations"] for f in findings)}


async def _collect(session, timeout):
    await asyncio.wait_for(session.initialize(), timeout)
    tools, cursor = [], None
    while True:
        listing = await asyncio.wait_for(session.list_tools(cursor=cursor) if cursor else session.list_tools(), timeout)
        tools += [t.model_dump(by_alias=True, mode="json") for t in listing.tools]
        cursor = getattr(listing, "next_cursor", None) or getattr(listing, "nextCursor", None)
        if not cursor:
            return tools


async def _list_tools(command, env=None, timeout=30, errlog=None, url=None):
    from mcp import ClientSession
    if url:
        from mcp.client.streamable_http import streamable_http_client
        async with streamable_http_client(url) as streams, ClientSession(streams[0], streams[1]) as session:
            return await _collect(session, timeout)
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=command[0], args=list(command[1:]), env=env)
    async with stdio_client(params, errlog=errlog or sys.stderr) as (read, write), ClientSession(read, write) as session:
        return await _collect(session, timeout)


def fetch_tools(command, env=None, timeout=30, errlog=None, url=None):
    return asyncio.run(_list_tools(command, env, timeout, errlog, url))


def to_text(result, command):
    c = result["counts"]
    out = [f"crosstrace mcp-check: {result['total']} tool(s) from `{' '.join(command)}` (read the tool list only; no tool was called)", ""]
    for f in result["tools"]:
        out.append(f"  {f['name']:<28} {LABEL[f['status']]}")
    out.append("")
    bad = c.get(CONFLICT, 0) + c.get(WRITE, 0)
    out.append(f"{c.get(SAFE, 0)} safe to resend, {c.get(WRITE_KEYED, 0) + c.get(WRITE, 0)} write(s) "
               f"({c.get(WRITE, 0)} without a key), {c.get(CONFLICT, 0)} to check, {c.get(UNMARKED_READ, 0)} could be marked read-only.")
    if result["without_annotations"]:
        out.append(f"{result['without_annotations']} of {result['total']} tool(s) carry no annotations at all, so a client has to guess for them.")
    out += ["", "What to do:",
            "  - client or agent: resend a tool after an unknown outcome only if it is marked readOnlyHint or idempotentHint; otherwise raise an",
            "    error saying the call may or may not have run.",
            "  - server: mark read-only tools `readOnlyHint: true`, repeat-safe tools `idempotentHint: true`, and let writes take an idempotency key.",
            "",
            "This is a read of what the server says about itself, not a test of what it does. The test: put `crosstrace mcp-wrap -- <command>` in",
            "your agent's MCP config and run `crosstrace test`."]
    return "\n".join(out) + ("\n" if bad == 0 else "\n")


def to_markdown(result, command):
    rows = "\n".join(f"| `{f['name']}` | {LABEL[f['status']]} |" for f in result["tools"])
    return (f"### CrossTrace mcp-check: {result['total']} tool(s)\n\n`{' '.join(command)}`. Read the tool list only; no tool was called.\n\n"
            f"| tool | finding |\n|---|---|\n{rows}\n\nThis reads what the server says about itself; it does not test what it does.\n")


def main(command, as_json=False, md=None, strict=False, timeout=30, out=None, url=None):
    out = out or sys.stdout
    command = [url] if url else command          # what is shown in the report: the address of a remote server, or the command of a local one
    import tempfile
    errlog = tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace")     # the server's stderr: kept for the error message, not printed
    try:
        tools = fetch_tools(None if url else command, timeout=timeout, errlog=errlog, url=url)
    except ImportError:
        print("crosstrace: mcp-check needs the MCP client: pip install mcp", file=sys.stderr)
        return 3
    except FileNotFoundError:
        print(f"crosstrace: could not start the server: {command[0]!r} was not found", file=sys.stderr)
        return 3
    except Exception as exc:                                           # noqa: BLE001 - any failure to talk to the server is a setup problem
        errlog.seek(0)
        tail = errlog.read()[-400:].strip()
        print(f"crosstrace: could not read the tool list from `{' '.join(command)}`: {type(exc).__name__}: {exc}"
              + (f"\nthe server said: {tail}" if tail else ""), file=sys.stderr)
        return 3
    result = lint(tools)
    if md:
        with open(md, "a", encoding="utf-8") as f:
            f.write(to_markdown(result, command))
    out.write((json.dumps({"command": command, **result}, indent=2) + "\n") if as_json else to_text(result, command))
    problems = result["counts"].get(CONFLICT, 0) + result["counts"].get(WRITE, 0)
    return 1 if (strict and problems) else 0
