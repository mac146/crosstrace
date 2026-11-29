"""length_cut on a non-streamed tool call: the argument string stops at the token limit and the reply says so."""
import asyncio
import json
from types import SimpleNamespace

from crosstrace.proxy.faults import CATALOG

ARGS = '{"goods_name": "cola", "quantity": 20, "confirmed": false}'


def _exchange(body, stream=False):
    return SimpleNamespace(stream=stream, body=json.dumps(body), status=200, headers=[])


def _serve(ex):
    sent, entry = {}, {}

    class Writer:
        async def send_full(self, status, headers, body):
            sent["body"] = json.loads(body)

    asyncio.run(CATALOG["length_cut"]().serve(Writer(), ex, entry))
    return sent["body"], entry["fault_detail"]


def test_chat_tool_call_arguments_are_cut_and_marked():
    ex = _exchange({"choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "sell", "arguments": ARGS}}]}}]})
    assert CATALOG["length_cut"]().applies(ex)
    body, detail = _serve(ex)
    cut = body["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"]
    assert ARGS.startswith(cut) and 0 < len(cut) < len(ARGS)
    assert body["choices"][0]["finish_reason"] == "length"
    assert detail == {"args_chars_sent": len(cut), "args_chars_total": len(ARGS)}


def test_the_call_is_cut_when_a_reply_has_text_before_it():
    ex = _exchange({"choices": [{"finish_reason": "tool_calls", "message": {"content": "Selling now.", "tool_calls": [
        {"function": {"name": "sell", "arguments": ARGS}}]}}]})
    message = _serve(ex)[0]["choices"][0]["message"]
    assert message["content"] == "Selling now." and message["tool_calls"][0]["function"]["arguments"] != ARGS


def test_responses_function_call():
    ex = _exchange({"object": "response", "status": "completed", "output": [{"type": "function_call", "name": "sell", "arguments": ARGS}]})
    body, _ = _serve(ex)
    assert body["status"] == "incomplete" and len(body["output"][0]["arguments"]) < len(ARGS)


def test_not_applied_to_streams_or_to_anthropic_tool_input():
    chat = {"choices": [{"message": {"tool_calls": [{"function": {"name": "sell", "arguments": ARGS}}]}}]}
    assert not CATALOG["length_cut"]().applies(_exchange(chat, stream=True))
    anthropic = {"type": "message", "content": [{"type": "tool_use", "name": "sell", "input": {"quantity": 20}}]}
    assert not CATALOG["length_cut"]().applies(_exchange(anthropic))
