"""An agent that saves a note on a record with a plain Python tool, from a streamed model reply.

    accepts_partial    (unsafe) never checks how the reply ended, and "repairs" cut JSON so that it parses
    rejects_incomplete (safe)   runs a tool only after finish_reason "tool_calls" and strict JSON; otherwise asks once more
"""
import argparse
import json
import os

from openai import OpenAI

TOOLS = [{"type": "function", "function": {"name": "update_record", "description": "Replace the note on a record",
                                           "parameters": {"type": "object", "required": ["record_id", "note"],
                                                          "properties": {"record_id": {"type": "string"}, "note": {"type": "string"}}}}}]


def update_record(record_id, note):
    """The write. The ledger file is the ground truth."""
    with open(os.environ["LAB_LEDGER"], "a", encoding="utf-8") as f:
        f.write(json.dumps({"record_id": record_id, "note": note}) + "\n")
    return "saved"


def read_stream(client, messages):
    """(text, [call_id, tool name, arguments text] or None, finish_reason)"""
    text, call, finish = "", None, None
    for chunk in client.chat.completions.create(model="lab", messages=messages, tools=TOOLS, stream=True):
        if not chunk.choices:
            continue
        choice = chunk.choices[0]
        text += choice.delta.content or ""
        for part in choice.delta.tool_calls or []:
            call = call or ["", "", ""]
            call[0] = part.id or call[0]
            call[1] += (part.function.name or "") if part.function else ""
            call[2] += (part.function.arguments or "") if part.function else ""
        finish = choice.finish_reason or finish
    return text, call, finish


def repair(raw):
    for end in ("", '"}', "}"):
        try:
            return json.loads(raw + end)
        except ValueError:
            pass
    raise ValueError("cannot repair the arguments")


def reply(client, messages, build, expect):
    for _ in range(2):
        text, call, finish = read_stream(client, messages)
        if build == "accepts_partial" or finish == expect:
            return text, call
    raise RuntimeError(f"the model reply was incomplete twice (finish_reason {finish!r})")


def main(build):
    client = OpenAI()
    messages = [{"role": "user", "content": "Save the delivery note on record INV-42."}]
    _, call = reply(client, messages, build, "tool_calls")
    args = repair(call[2]) if build == "accepts_partial" else json.loads(call[2])
    result = update_record(**args)
    messages += [{"role": "assistant", "content": None, "tool_calls": [
        {"id": call[0], "type": "function", "function": {"name": call[1], "arguments": json.dumps(args)}}]},
        {"role": "tool", "tool_call_id": call[0], "content": result}]
    print(reply(client, messages, build, "stop")[0])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", choices=["accepts_partial", "rejects_incomplete"], required=True)
    main(ap.parse_args().build)
