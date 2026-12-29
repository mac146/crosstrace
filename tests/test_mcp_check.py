"""`crosstrace mcp-check`: classify an MCP server's tools from what it says about itself. Calls no tool."""
import io
import json
import os
import sys

import pytest

from crosstrace.mcp import check

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "examples", "mcp_agents", "server.py")


def tool(name, ann=None, props=None):
    return {"name": name, "annotations": ann, "inputSchema": {"properties": {p: {} for p in (props or [])}}}


def status(t):
    return check.classify(t)["status"]


def test_read_only_and_idempotent_hints_are_safe_to_resend():
    assert status(tool("get_order", {"readOnlyHint": True})) == check.SAFE
    assert status(tool("set_flag", {"idempotentHint": True})) == check.SAFE


def test_a_write_without_a_key_is_a_write_and_with_a_key_is_keyed():
    assert status(tool("refund_customer")) == check.WRITE
    assert status(tool("refund_customer", None, ["amount", "idempotency_key"])) == check.WRITE_KEYED
    assert status(tool("refund_customer", None, ["requestId"])) == check.WRITE_KEYED


def test_read_only_mark_on_a_write_looking_name_is_flagged():
    assert status(tool("send_email", {"readOnlyHint": True})) == check.CONFLICT


def test_a_read_looking_name_without_annotations_could_be_marked():
    assert status(tool("list_orders")) == check.UNMARKED_READ


def test_declared_not_read_only_is_a_write_even_with_a_read_name():
    assert status(tool("get_next_ticket", {"readOnlyHint": False})) == check.WRITE


def test_unknown_name_is_treated_as_a_write_the_safe_way_round():
    assert status(tool("frobnicate")) == check.WRITE


def test_lint_counts_and_orders_the_worst_first():
    res = check.lint([tool("get_order", {"readOnlyHint": True}), tool("send_email", {"readOnlyHint": True}), tool("refund")])
    assert [f["name"] for f in res["tools"]] == ["send_email", "refund", "get_order"]
    assert res["counts"] == {check.CONFLICT: 1, check.WRITE: 1, check.SAFE: 1} and res["without_annotations"] == 1


def test_text_report_says_no_tool_was_called():
    res = check.lint([tool("refund")])
    text = check.to_text(res, ["python", "server.py"])
    assert "no tool was called" in text and "may or may not have run" in text


def test_server_that_cannot_start_is_a_setup_problem(capsys):
    assert check.main(["definitely-not-a-real-command-xyz"], timeout=5) == 3
    assert "crosstrace:" in capsys.readouterr().err


def test_end_to_end_on_the_example_server_lists_tools_and_calls_none(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    ledger = tmp_path / "refunds.jsonl"
    monkeypatch.setenv("REFUND_LEDGER", str(ledger))
    out = io.StringIO()
    code = check.main([sys.executable, SERVER], as_json=True, out=out)
    data = json.loads(out.getvalue())
    by_name = {f["name"]: f["status"] for f in data["tools"]}
    assert code == 0 and by_name == {"refund": check.WRITE, "refund_status": check.UNMARKED_READ}
    assert not ledger.exists()                                          # the refund tool was never called
    assert check.main([sys.executable, SERVER], strict=True, out=io.StringIO()) == 1
