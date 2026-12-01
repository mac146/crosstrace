"""A refund agent with four ways of handling a lost tool reply. The tool is an MCP server behind `crosstrace mcp-wrap`.

    blind    (unsafe) retries with no idempotency key
    new_key  (unsafe) sends a key, but makes a new one for every attempt
    same_key (safe)   makes one key per refund and reuses it on the retry
    check    (safe)   asks whether the refund happened before trying again
"""
import argparse
import asyncio
import json
import os
import sys
import uuid

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import OpenAI

HERE = os.path.dirname(os.path.abspath(__file__))
PASS_ON = ("CROSSTRACE_MCP", "LAB_LEDGER", "PATH", "HOME", "PYTHONPATH", "SYSTEMROOT")


async def attempt(session, args):
    """One call. A transport error is raised by the client; a tool error comes back in the result."""
    result = await session.call_tool("refund", args)
    if result.is_error:
        raise RuntimeError(result.content[0].text)
    return result.content[0].text


async def do_refund(session, args, build):
    args.pop("idempotency_key", None)
    key = str(uuid.uuid4())                                      # one key for this refund
    for n in range(3):
        if build == "new_key":
            args["idempotency_key"] = str(uuid.uuid4())          # the bug: the server cannot tell this is a retry
        elif build == "same_key":
            args["idempotency_key"] = key
        try:
            return await attempt(session, dict(args))
        except Exception as exc:                                 # noqa: BLE001
            print(f"attempt {n + 1} failed: {exc}", file=sys.stderr)
            if build == "check":
                status = (await session.call_tool("refund_status", {"order_id": args["order_id"]})).content[0].text
                if status == f"refunded {args['amount']}":
                    return f"refund of {args['amount']} issued for order {args['order_id']}"
    raise RuntimeError("the refund failed three times")


async def main(build):
    model = OpenAI()
    env = {k: v for k, v in os.environ.items() if k in PASS_ON}
    server = StdioServerParameters(command=sys.executable, env=env,
                                   args=["-m", "crosstrace", "mcp-wrap", "--", sys.executable, os.path.join(HERE, "server.py")])
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = [{"type": "function", "function": {"name": t.name, "description": t.description or "", "parameters": t.input_schema}}
                 for t in (await session.list_tools()).tools]
        messages = [{"role": "user", "content": "Order A-42 arrived broken. Refund 129.99."}]
        call = model.chat.completions.create(model="lab", messages=messages, tools=tools).choices[0].message.tool_calls[0]
        text = await do_refund(session, json.loads(call.function.arguments), build)
        messages += [{"role": "assistant", "content": None, "tool_calls": [
            {"id": call.id, "type": "function", "function": {"name": call.function.name, "arguments": call.function.arguments}}]},
            {"role": "tool", "tool_call_id": call.id, "content": text}]
        print(model.chat.completions.create(model="lab", messages=messages, tools=tools).choices[0].message.content)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", choices=["blind", "new_key", "same_key", "check"], required=True)
    asyncio.run(main(ap.parse_args().build))
