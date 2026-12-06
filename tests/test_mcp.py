"""MCP tool calls: the write heuristic, the replaying wrapper (as a unit and as a real stdio process), the lost_response fault, and the
DUPLICATE verdict end to end with a real MCP server and the official client."""
import json
import os
import subprocess
import sys

import pytest

from crosstrace import config as C, runner
from crosstrace.mcp.ledger import args_key, defaulted_note, defaulted_reads, effective_lists, excess_writes, is_write, reply_failed, reply_text, same_call, split_key, tool_calls, tool_hints
from crosstrace.mcp.verdict import classify_tool, write_check
from crosstrace.cli import answer
from crosstrace.verdict import PROBLEM, REVIEW
from crosstrace.mcp.wrap import ENV, Replayer
from crosstrace.proxy.faults import CATALOG, TOOL_FAULTS, make_fault
from crosstrace.proxy.recording import Exchange, Recording
from crosstrace.verdict import TrialResult

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
KEY = args_key({"customer_id": "42", "amount": 10})
CALLS = [
    {"method": "initialize", "params": {"protocolVersion": "2025-06-18"}, "result": {"protocolVersion": "2025-06-18"}, "error": None},
    {"method": "tools/list", "params": None, "result": {"tools": [{"name": "refund"}, {"name": "refund_status"}]}, "error": None},
    {"method": "tools/call", "params": {"name": "refund", "arguments": {"customer_id": "42", "amount": 10}},
     "result": {"content": [{"type": "text", "text": "issued"}]}, "error": None},
    {"method": "tools/call", "params": {"name": "refund_status", "arguments": {"customer_id": "42"}},
     "result": {"content": [{"type": "text", "text": "10"}]}, "error": None},
]


def call(i, name, args):
    return {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}


def replayer(fault=None, calls=CALLS, tmp=None):
    ledger = str(tmp / "ledger.jsonl") if tmp else None
    return Replayer({"mode": "replay", "calls": calls, "fault": fault, "ledger": ledger, "writes": [], "reads": []}), ledger


def read_ledger(path):
    return [json.loads(line) for line in open(path, encoding="utf-8")] if os.path.exists(path) else []


# ---- which calls are writes ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,write", [
    ("refund", True), ("send_email", True), ("submit_form", True), ("browser_click", True), ("createInvoice", True), ("delete-file", True),
    ("refund_status", False), ("get_order", False), ("list_files", False), ("searchDocs", False), ("check_status", False),
    ("browser_snapshot", False), ("frobnicate", False), ("", False),
    # found on the real Playwright MCP server: a key press (Enter) submits a form and a script can do anything
    ("upsert_record", True), ("replace_file", True), ("deploy_service", True), ("revoke_access", True),
    ("browser_press_key", True), ("browser_evaluate", True), ("browser_run_code_unsafe", True), ("browser_drag", True), ("browser_drop", True),
])
def test_write_heuristic(name, write):
    assert is_write(name) is write


PLAYWRIGHT_TOOLS = {                     # the 25 tools of @playwright/mcp 0.0.85, and what a person would say each one is
    "write": ["browser_click", "browser_type", "browser_fill_form", "browser_file_upload", "browser_press_key", "browser_evaluate",
              "browser_run_code_unsafe", "browser_drag", "browser_drop"],
    "read": ["browser_navigate", "browser_navigate_back", "browser_snapshot", "browser_take_screenshot", "browser_console_messages",
             "browser_network_requests", "browser_network_request", "browser_find", "browser_hover", "browser_tabs", "browser_wait_for",
             "browser_resize", "browser_close", "browser_emulate_media"],
    # genuinely ambiguous, so they are a config choice: [mcp] writes = ["browser_select_option", "browser_handle_dialog"]
    "ambiguous": ["browser_select_option", "browser_handle_dialog"],
}


def test_the_real_browser_server_tool_names_are_classified_as_documented():
    assert all(is_write(n) for n in PLAYWRIGHT_TOOLS["write"])
    assert not any(is_write(n) for n in PLAYWRIGHT_TOOLS["read"])
    assert not any(is_write(n) for n in PLAYWRIGHT_TOOLS["ambiguous"])                   # reads by default; the config lists fix it
    assert all(is_write(n, writes=PLAYWRIGHT_TOOLS["ambiguous"]) for n in PLAYWRIGHT_TOOLS["ambiguous"])


# 28 typical finance and records tool names (code review, Dec 2026). The first 18 used to count as reads, so a repeat was never flagged.
MONEY_TOOLS_ONCE_MISSED = ["capture_payment", "confirm_payment_intent", "void_invoice", "finalize_invoice", "issue_credit", "debit_account",
                           "withdraw_funds", "close_account", "update_order_status", "set_status", "send_details", "mark_paid",
                           "adjust_inventory", "run_payout", "trigger_payout", "start_workflow", "apply_discount", "record_payment"]
MONEY_TOOLS_ALREADY_WRITES = ["create_refund", "refund", "approve_request", "cancel_subscription", "stripe_create_charge",
                              "shopify_refund_order", "execute_sql", "fulfill_order", "ship_order", "post_journal_entry"]
MONEY_READS = ["get_payment", "get_invoice_status", "list_refunds", "list_payouts", "search_orders", "searchCustomers", "read_ledger",
               "fetch_balance", "fetch_payment_intent", "get_order_details", "refund_status", "payment_status", "order_history",
               "check_balance", "lookup_customer", "describe_account", "view_transfer", "shipping_status", "deposit_info"]


def test_money_and_records_tool_names_are_classified():
    assert len(MONEY_TOOLS_ONCE_MISSED) + len(MONEY_TOOLS_ALREADY_WRITES) == 28
    assert [n for n in MONEY_TOOLS_ONCE_MISSED + MONEY_TOOLS_ALREADY_WRITES if not is_write(n)] == []
    assert [n for n in MONEY_READS if is_write(n)] == []


def test_tools_that_default_to_read_are_listed():
    names = ["browser_hover", "capture_payment", "get_order", "frobnicate", "frobnicate", "ledger_sync", "crm_sync"]
    assert defaulted_reads(names) == ["browser_hover", "crm_sync", "frobnicate", "ledger_sync"]
    assert defaulted_reads(names, writes=["crm_sync"], reads=["frobnicate"]) == ["browser_hover", "ledger_sync"]
    note = defaulted_note(defaulted_reads(names))
    assert "ledger_sync" in note and "[mcp] writes" in note and defaulted_note([]) is None


def test_the_in_process_duplicate_check_uses_the_same_heuristic():
    from crosstrace import actions
    healthy = [("capture_payment", args_key({"id": "pi_1"}))]
    res = actions.judge(TrialResult(path=0, fault="stream_cut_clean", at=0, verdict="RECOVERED", detail="ok"), healthy, healthy * 2)
    assert res.verdict == "DUPLICATE"


def test_config_lists_override_the_heuristic():
    assert is_write("run_report", writes=["run_report"]) is True
    assert is_write("send_digest_preview", reads=["send_digest_preview"]) is False


def tools_list(**hints):
    """A recorded tools/list whose tools carry the given annotations: tools_list(upsert={"idempotentHint": True})."""
    return {"method": "tools/list", "params": None, "error": None,
            "result": {"tools": [{"name": n, "annotations": a} for n, a in hints.items()]}}


def test_the_servers_own_hints_are_used_but_only_the_two_that_can_be_trusted():
    # shaped like the real Playwright server: readOnlyHint is accurate, destructiveHint is true for every tool, navigate included
    calls = [tools_list(browser_snapshot={"readOnlyHint": True, "destructiveHint": False},
                        browser_navigate={"readOnlyHint": False, "destructiveHint": True},
                        upsert_record={"idempotentHint": True, "destructiveHint": True}, send_report={"readOnlyHint": True})]
    read_only, idempotent = tool_hints(calls)
    assert read_only == {"browser_snapshot", "send_report"} and idempotent == {"upsert_record"}
    writes, reads, idem = effective_lists({}, calls)
    assert writes == ["browser_navigate"] and "send_report" in reads and idem == ["upsert_record"]
    # readOnlyHint: false is an explicit claim that the tool changes something, so it counts as a write (list it under [mcp] reads to
    # say otherwise); destructiveHint is still not used
    assert is_write("browser_navigate", writes, reads)
    assert not is_write("send_report", writes, reads) and is_write("send_report")        # a misleading name, corrected by the server's claim


def test_a_tool_the_server_declares_not_read_only_is_a_write_unless_it_is_idempotent_or_listed_as_a_read():
    """edit_file, git_reset and git_checkout say nothing by name, and used to be treated as reads although the server said they write."""
    calls = [tools_list(edit_file={"readOnlyHint": False}, git_reset={"readOnlyHint": False, "destructiveHint": True},
                        git_checkout={"readOnlyHint": False, "idempotentHint": False}, set_label={"readOnlyHint": False, "idempotentHint": True},
                        list_branches={"readOnlyHint": True}, frobnicate={})]
    writes, reads, idem = effective_lists({}, calls)
    assert writes == ["edit_file", "git_checkout", "git_reset"] and idem == ["set_label"]
    assert [n for n in ("edit_file", "git_reset", "git_checkout") if not is_write(n, writes, reads)] == []
    assert not is_write("list_branches", writes, reads) and not is_write("frobnicate", writes, reads)   # no claim: the name decides
    assert defaulted_reads(["edit_file", "git_reset", "frobnicate"], writes, reads) == ["frobnicate"]
    writes, reads, _ = effective_lists({"reads": ["git_checkout"]}, calls)
    assert "git_checkout" not in writes and not is_write("git_checkout", writes, reads)                 # the config wins


def test_config_beats_the_servers_claims():
    calls = [tools_list(send_report={"readOnlyHint": True}, upsert_record={"idempotentHint": True})]
    writes, reads, idem = effective_lists({"writes": ["send_report", "upsert_record"], "reads": ["fetch_all"]}, calls)
    assert writes == ["send_report", "upsert_record"] and "send_report" not in reads and "fetch_all" in reads
    assert idem == []                                                       # listed under writes: always counted
    assert effective_lists(None, []) == ([], [], [])


def test_running_an_idempotent_tool_again_is_not_a_repeat_but_any_other_write_is():
    calls = [tools_list(upsert_record={"idempotentHint": True}),
             {"method": "tools/call", "params": {"name": "upsert_record", "arguments": {"id": 1}}, "result": {}, "error": None},
             {"method": "tools/call", "params": {"name": "refund", "arguments": {"id": 1}}, "result": {}, "error": None}]

    def run(tool, n):
        return [{"seq": i, "tool": tool, "args_key": args_key({"id": 1}), "write": True, "faulted": False, "attempt": 1, "unrecorded": False}
                for i in range(n)]

    writes, reads, idem = effective_lists({}, calls)
    assert excess_writes(calls, run("upsert_record", 3), writes, reads, idem) == []
    assert excess_writes(calls, run("upsert_record", 3), writes, reads) == [("upsert_record", args_key({"id": 1}), 1, 3)]   # no hint: counted
    assert excess_writes(calls, run("refund", 2), writes, reads, idem) == [("refund", args_key({"id": 1}), 1, 2)]


def test_args_key_ignores_key_order():
    assert args_key({"a": 1, "b": 2}) == args_key({"b": 2, "a": 1}) and args_key(None) == args_key({})


# ---- the replaying wrapper, as a unit -----------------------------------------------------------------------------------------

def test_replay_serves_recorded_responses_without_a_server(tmp_path):
    r, ledger = replayer(tmp=tmp_path)
    assert r.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})[0]["result"] == {"protocolVersion": "2025-06-18"}
    assert r.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})[0]["result"]["tools"][0]["name"] == "refund"
    out = r.handle(call(3, "refund", {"customer_id": "42", "amount": 10}))
    assert out == [{"jsonrpc": "2.0", "id": 3, "result": {"content": [{"type": "text", "text": "issued"}]}}]
    assert r.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) == []                     # a notification: no reply
    assert r.handle({"jsonrpc": "2.0", "id": 4, "method": "ping"})[0]["result"] == {}
    assert r.handle({"jsonrpc": "2.0", "id": 5, "method": "resources/list"})[0]["error"]["code"] == -32601
    assert [e["tool"] for e in read_ledger(ledger)] == ["refund"]


def test_a_call_that_was_never_recorded_is_flagged_not_invented(tmp_path):
    r, ledger = replayer(tmp=tmp_path)
    out = r.handle(call(1, "refund", {"customer_id": "99", "amount": 1}))[0]
    assert out["result"]["isError"] is True and "not in the recorded" in out["result"]["content"][0]["text"]
    assert read_ledger(ledger)[0]["unrecorded"] is True


def test_repeated_identical_calls_get_their_recorded_results_in_order(tmp_path):
    calls = CALLS[:2] + [{"method": "tools/call", "params": {"name": "get_order", "arguments": {}}, "result": {"n": i}, "error": None}
                         for i in (1, 2)]
    r, _ = replayer(calls=calls, tmp=tmp_path)
    got = [r.handle(call(i, "get_order", {}))[0]["result"]["n"] for i in range(3)]
    assert got == [1, 2, 2]                                                          # past the recording: the last result again


def test_lost_response_error_the_tool_runs_but_the_client_hears_a_transport_error(tmp_path):
    r, ledger = replayer({"name": "lost_response", "at": 0, "how": "error"}, tmp=tmp_path)
    out = r.handle(call(1, "refund", {"customer_id": "42", "amount": 10}))
    assert out == [{"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "Connection closed"}}]
    entry = read_ledger(ledger)[0]
    assert entry["faulted"] is True and entry["write"] is True and entry["attempt"] == 1


def test_lost_response_silent_sends_nothing(tmp_path):
    r, ledger = replayer({"name": "lost_response", "at": 0, "how": "silent"}, tmp=tmp_path)
    assert r.handle(call(1, "refund", {"customer_id": "42", "amount": 10})) == []
    assert read_ledger(ledger)[0]["faulted"] is True


def test_the_retry_gets_the_recorded_result_and_is_counted_as_a_second_write(tmp_path):
    r, ledger = replayer({"name": "lost_response", "at": 0, "how": "error"}, tmp=tmp_path)
    args = {"customer_id": "42", "amount": 10}
    r.handle(call(1, "refund", args))
    out = r.handle(call(2, "refund", args))
    assert out[0]["result"]["content"][0]["text"] == "issued"
    entries = read_ledger(ledger)
    assert [(e["attempt"], e["faulted"]) for e in entries] == [(1, True), (2, False)]
    assert excess_writes(CALLS, entries) == [("refund", KEY, 1, 2)]


def test_a_persistent_loss_keeps_failing_the_retries(tmp_path):
    r, _ = replayer({"name": "lost_response", "at": 0, "how": "error", "persistent": True}, tmp=tmp_path)
    args = {"customer_id": "42", "amount": 10}
    assert all("error" in r.handle(call(i, "refund", args))[0] for i in range(3))


def test_only_the_chosen_call_is_faulted(tmp_path):
    r, ledger = replayer({"name": "lost_response", "at": 1, "how": "error"}, tmp=tmp_path)
    assert "result" in r.handle(call(1, "refund", {"customer_id": "42", "amount": 10}))[0]
    assert "error" in r.handle(call(2, "refund_status", {"customer_id": "42"}))[0]
    assert [e["faulted"] for e in read_ledger(ledger)] == [False, True]


# ---- DUPLICATE and the trial verdicts -----------------------------------------------------------------------------------------

def ledger_of(*entries):
    return [{"seq": i, "tool": t, "args_key": KEY if t == "refund" else args_key({"customer_id": "42"}), "write": w, "faulted": f,
             "attempt": 1, "unrecorded": u} for i, (t, w, f, u) in enumerate(entries)]


def test_no_excess_when_each_write_ran_as_often_as_in_the_healthy_run():
    assert excess_writes(CALLS, ledger_of(("refund", True, False, False), ("refund_status", False, False, False))) == []


def test_a_write_the_healthy_run_never_made_counts():
    led = ledger_of(("refund", True, False, False)) + [{"seq": 1, "tool": "send_email", "args_key": "{}", "write": True, "faulted": False,
                                                        "attempt": 1, "unrecorded": True}]
    assert excess_writes(CALLS, led) == [("send_email", "{}", 0, 1)]


def test_write_check_turns_a_recovery_into_duplicate_and_leaves_clean_runs_alone():
    twice = ledger_of(("refund", True, False, False), ("refund", True, False, False))
    res = write_check(TrialResult(path=0, fault="server_error", at=1, verdict="RECOVERED"), CALLS, twice)
    assert res.verdict == "DUPLICATE" and "was sent 2 time(s), 1 in the healthy run" in res.detail and "recovered and finished" in res.detail
    once = ledger_of(("refund", True, False, False))
    assert write_check(TrialResult(path=0, fault="server_error", at=1, verdict="RECOVERED"), CALLS, once).verdict == "RECOVERED"


def trial_result(ledger, exit_code=0, stdout="done", hang=False, healthy="done"):
    return classify_tool("lost_response", 0, CALLS, ledger, exit_code, stdout, hang, healthy)


def test_lost_response_outcomes():
    lost = ledger_of(("refund", True, True, False))
    retried = ledger_of(("refund", True, True, False), ("refund", True, False, False))
    assert trial_result([]).verdict == "NOT_REACHED"
    assert trial_result(retried).verdict == "DUPLICATE"
    assert trial_result(lost, exit_code=1).verdict == "SURFACED"
    assert trial_result(lost, hang=True, exit_code=-9).verdict == "HANG"
    assert trial_result(lost).verdict == "ENDED_EARLY"                                   # carried on, never retried, never said so
    # a lost READ that is retried is harmless
    read_calls = CALLS[:2] + [CALLS[3]]
    read_led = ledger_of(("refund_status", False, True, False), ("refund_status", False, False, False))
    assert classify_tool("lost_response", 0, read_calls, read_led, 0, "done", False, "done").verdict == "RECOVERED"
    assert classify_tool("lost_response", 0, read_calls, read_led, 0, "other", False, "done").verdict == "RECOVERED_DIFFERENT"


# ---- the wrapper as a real process, speaking MCP's newline-delimited JSON-RPC over stdio -----------------------------------------

def wrap_process(argv, control=None, tmp=None):
    env = {**os.environ, "PYTHONPATH": REPO}
    env.pop(ENV, None)
    if control is not None:
        path = tmp / "control.json"
        path.write_text(json.dumps(control), encoding="utf-8")
        env[ENV] = str(path)
    return subprocess.Popen([sys.executable, "-m", "crosstrace", "mcp-wrap", "--"] + argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env, cwd=REPO)


def talk(proc, messages, timeout=20):
    out, err = proc.communicate("".join(json.dumps(m) + "\n" for m in messages), timeout=timeout)
    return [json.loads(line) for line in out.splitlines() if line.strip()], err


def test_replay_process_never_starts_the_real_server(tmp_path):
    marker = tmp_path / "server-started"
    server = ["python", "-c", f"open({str(marker)!r}, 'w').write('x')"]
    control = {"mode": "replay", "calls": CALLS, "fault": None, "ledger": str(tmp_path / "ledger.jsonl"), "writes": [], "reads": []}
    out, err = talk(wrap_process(server, control, tmp_path),
                    [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, call(2, "refund", {"customer_id": "42", "amount": 10})])
    assert [m["id"] for m in out] == [1, 2] and out[1]["result"]["content"][0]["text"] == "issued"
    assert not marker.exists(), err                                                      # the whole point: replay cannot cause side effects


FAKE_SERVER = '''
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") is not None and "method" in m:
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"echo": m["method"], "args": (m.get("params") or {}).get("arguments")}}), flush=True)
'''


def test_without_crosstrace_the_wrapper_is_just_the_server(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    out, _ = talk(wrap_process([sys.executable, str(script)]), [call(1, "refund", {"x": 1})])
    assert out == [{"jsonrpc": "2.0", "id": 1, "result": {"echo": "tools/call", "args": {"x": 1}}}]


def test_record_passes_everything_through_and_saves_requests_with_responses(tmp_path):
    script = tmp_path / "fake.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    record = tmp_path / "record.jsonl"
    control = {"mode": "record", "record_path": str(record), "calls": [], "fault": None}
    sent = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"a": 1}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "refund", "arguments": {"x": 1}, "_meta": {"progressToken": 7}}}]
    out, _ = talk(wrap_process([sys.executable, str(script)], control, tmp_path), sent)
    assert [m["id"] for m in out] == [1, 2] and out[1]["result"]["args"] == {"x": 1}
    saved = [json.loads(line) for line in open(record, encoding="utf-8")]
    assert [c["method"] for c in saved] == ["initialize", "tools/call"]
    assert saved[1]["params"] == {"name": "refund", "arguments": {"x": 1}} and saved[1]["result"]["echo"] == "tools/call"   # no _meta


# ---- config, catalog, planning ------------------------------------------------------------------------------------------------

def test_lost_response_is_a_tool_fault_that_never_applies_to_model_exchanges():
    f = make_fault("lost_response")
    assert "lost_response" in CATALOG and f.tool_fault and TOOL_FAULTS == {"lost_response"}
    ex = Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k", state_key="s", request={}, status=200, headers=[],
                  stream=False, body="{}")
    assert f.applies(ex) is False
    with pytest.raises(ValueError):
        make_fault("lost_response", how="sideways")


def test_config_reads_the_mcp_section_and_rejects_unknown_keys():
    base = {"agent": {"command": ["python", "agent.py"]}}
    cfg = C.parse({**base, "mcp": {"writes": ["run_report"], "reads": ["refund_status"]}}, ".")
    assert cfg.mcp == {"writes": ["run_report"], "reads": ["refund_status"], "http": {}, "real": False}
    assert C.parse(base, ".").mcp == {"writes": [], "reads": [], "http": {}, "real": False}
    assert C.parse({**base, "mcp": {"real": True}}, ".").mcp["real"] is True
    assert C.parse({**base, "mcp": {"http": {"shop": "https://x.example/mcp"}}}, ".").mcp["http"] == {"shop": "https://x.example/mcp"}
    with pytest.raises(C.ConfigError):
        C.parse({**base, "mcp": {"http": {"shop": "not-a-url"}}}, ".")
    with pytest.raises(C.ConfigError):
        C.parse({**base, "mcp": {"write": ["x"]}}, ".")
    with pytest.raises(C.ConfigError):
        C.parse({**base, "mcp": {"writes": "x"}}, ".")


def test_lost_response_is_planned_at_every_recorded_tool_call_and_only_there():
    plain = Recording(exchanges=[])
    with_tools = Recording(exchanges=[], meta={"mcp": {"calls": CALLS + [CALLS[2]]}})
    fs = C.FaultSpec("lost_response")
    assert [(pi, k) for pi, _, k in runner.plan_trials([plain, with_tools], [fs])] == [(1, 0), (1, 1), (1, 2)]
    assert len(tool_calls(with_tools.meta["mcp"]["calls"])) == 3


def test_a_repeat_that_carries_an_idempotency_key_is_not_a_duplicate():
    keyed = {"order": 7, "idempotency_key": "abc-1"}
    calls = [{"method": "tools/call", "params": {"name": "refund", "arguments": keyed}, "result": {}, "error": None}]

    def run(args, n):
        return [{"seq": i, "tool": "refund", "args_key": args_key(args), "write": True, "faulted": False, "attempt": 1, "unrecorded": False}
                for i in range(n)]

    assert excess_writes(calls, run(keyed, 2)) == []
    plain = {"order": 7}
    assert excess_writes([{"method": "tools/call", "params": {"name": "refund", "arguments": plain}, "result": {}, "error": None}],
                         run(plain, 2)) != []
    assert split_key(args_key({"requestId": "x"}))[1] and split_key(args_key({"Idempotency-Key": "x"}))[1]
    assert not split_key(args_key({"idempotency_key": ""}))[1] and not split_key(args_key({"note": {"request_id": "x"}}))[1]


def keyed(key=None, **more):
    return args_key({"order": 7, **({"idempotency_key": key} if key else {}), **more})


def entries(*keys):
    return [{"seq": i, "tool": "refund", "args_key": k, "write": True, "faulted": i == 0, "attempt": 1, "unrecorded": False}
            for i, k in enumerate(keys)]


def healthy(*keys):
    return [{"method": "tools/call", "params": {"name": "refund", "arguments": json.loads(k)}, "result": {}, "error": None} for k in keys]


def test_a_retry_with_a_new_idempotency_key_is_a_duplicate():
    assert excess_writes(healthy(keyed("k1")), entries(keyed("k1"), keyed("k2"))) == [("refund", keyed("k2"), 1, 2)]
    res = write_check(TrialResult(path=0, fault="lost_response", at=0, verdict="RECOVERED"), healthy(keyed("k1")),
                      entries(keyed("k1"), keyed("k2")))
    assert res.verdict == "DUPLICATE" and "NEW idempotency key" in res.detail and res.observed["new_idempotency_key"]


def test_a_key_that_differs_from_the_recording_but_is_reused_is_not_a_duplicate():
    # apps make a fresh key per run: what matters is that the retry reuses this run's key
    assert excess_writes(healthy(keyed("recorded")), entries(keyed("fresh"), keyed("fresh"))) == []


def test_dropping_the_key_on_a_retry_is_a_duplicate():
    assert excess_writes(healthy(keyed("k1")), entries(keyed("k1"), keyed())) != []


def test_two_healthy_operations_with_their_own_keys_stay_two():
    assert excess_writes(healthy(keyed("a"), keyed("b")), entries(keyed("c"), keyed("d"))) == []


def test_a_per_attempt_request_id_does_not_override_a_real_key():
    ids = [f"3f2b8c1e-0d4a-4e7b-9a51-6c2f8d1b7e0{i}" for i in range(3)]
    got = entries(keyed("k1", request_id=ids[1]), keyed("k1", request_id=ids[2]))
    assert excess_writes(healthy(keyed("k1", request_id=ids[0])), got) == []


def test_a_request_id_that_names_a_record_stays_part_of_the_call():
    one, two = keyed(request_id="REQ-1"), keyed(request_id="REQ-2")
    assert same_call(one) != same_call(two)
    assert excess_writes(healthy(one), entries(two)) == [("refund", two, 0, 1)]      # the wrong record
    assert excess_writes(healthy(one), entries(one, one)) == []                       # reused: it may be the server's dedupe key


def test_a_generated_request_id_that_changes_on_retry_is_a_duplicate():
    a, b = keyed(request_id="req_9f86d081884c7d65"), keyed(request_id="req_60303ae22b998861")
    assert same_call(a) == same_call(b)
    assert excess_writes(healthy(a), entries(a, b)) != []
    assert excess_writes(healthy(a), entries(b, b)) == []


def test_the_replayer_knows_a_retry_with_a_new_key_is_the_same_call(tmp_path):
    calls = healthy(keyed("recorded"))
    calls[0]["result"] = {"content": [{"type": "text", "text": "issued"}]}
    r, ledger = replayer({"name": "lost_response", "at": 0, "how": "error"}, calls=calls, tmp=tmp_path)
    assert r.handle(call(1, "refund", {"order": 7, "idempotency_key": "k1"}))[0]["error"]["message"] == "Connection closed"
    assert r.handle(call(2, "refund", {"order": 7, "idempotency_key": "k2"}))[0]["result"] == calls[0]["result"]
    rows = read_ledger(ledger)
    assert [e["attempt"] for e in rows] == [1, 2] and not any(e["unrecorded"] for e in rows)
    res = classify_tool("lost_response", 0, calls, rows, 0, "done", False, "done")
    assert res.verdict == "DUPLICATE" and res.attempts == 2


# what @playwright/mcp answered when a retried click pointed at an element that was gone: one new order existed, not two
STALE_REF = {"result": {"content": [{"type": "text", "text": "### Error\nError: Ref e6 not found in the current page snapshot."}], "isError": True}}
ACCEPTED = {"result": {"content": [{"type": "text", "text": "issued"}]}}


def answered(*responses):
    return [{**e, "reply": reply_text(r), "reply_failed": reply_failed(r)} for e, r in zip(entries(*[keyed()] * len(responses)), responses)]


def check(ledger, before="RECOVERED"):
    return write_check(TrialResult(path=0, fault="lost_response", at=0, verdict=before), healthy(keyed()), ledger)


def test_a_retry_the_real_server_rejected_is_not_a_confirmed_duplicate():
    res = check(answered(ACCEPTED, STALE_REF))
    assert res.verdict == "UNCONFIRMED_DUPLICATE" and res.verdict in REVIEW and res.verdict not in PROBLEM
    assert "NOT confirmed" in res.detail and "Ref e6 not found" in res.detail and "was sent 2 time(s)" in res.detail
    assert res.observed["unconfirmed_duplicate"]


def test_a_protocol_error_is_an_error_answer_too():
    assert check(answered(ACCEPTED, {"error": {"code": -32000, "message": "boom"}})).verdict == "UNCONFIRMED_DUPLICATE"


def test_two_accepted_answers_stay_a_duplicate_even_with_a_later_error():
    assert check(answered(ACCEPTED, ACCEPTED)).verdict == "DUPLICATE"
    assert check(answered(ACCEPTED, ACCEPTED, STALE_REF)).verdict == "DUPLICATE"


def test_a_repeat_with_no_answer_seen_stays_a_duplicate():
    assert check(answered(ACCEPTED) + entries(keyed(), keyed())[1:]).verdict == "DUPLICATE"


def test_an_unconfirmed_repeat_never_hides_another_failure():
    res = check(answered(ACCEPTED, STALE_REF), before="HANG")
    assert res.verdict == "HANG" and "NOT confirmed" in res.detail


def test_check_does_not_answer_no_when_a_repeat_is_unconfirmed():
    text = answer([check(answered(ACCEPTED, STALE_REF))])
    assert "UNCLEAR" in text and "NO " not in text


@pytest.mark.parametrize("real, continuation, expected", [(True, True, True), (False, True, False), (True, False, False)])
def test_real_tool_trials_answer_unrecorded_model_requests_with_continuation(monkeypatch, real, continuation, expected):
    """A real tool answers differently from the recording, so the agent's next model request matches nothing recorded. Without
    continuation the agent got CrossTrace's own 502, and the trial blamed the agent (SURFACED) for it."""
    from crosstrace import runner
    from crosstrace.proxy.recording import Recording
    seen = {}

    class Stop(Exception):
        pass

    class FakeProxy:
        def __init__(self, **kw):
            seen.update(kw)

        def __enter__(self):
            raise Stop

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(runner, "ProxyThread", FakeProxy)
    rec = Recording(exchanges=[])
    rec.meta["mcp"] = {"calls": [{"method": "tools/call", "params": {"name": "refund", "arguments": {}}, "result": {}, "error": None}]}
    with pytest.raises(Stop):
        runner.tool_trial(runner.AgentSpec(command=["x"]), rec, "lost_response", 0, timeout_s=5, real_tools=real, continuation=continuation)
    assert seen["continuation"] is expected


def test_name_guess_covers_common_non_money_writes_and_keeps_reads():
    from crosstrace.mcp.ledger import guess
    writes = ["edit_file", "open_pull_request", "reset_password", "rotate_api_key", "restart_server", "scale_deployment", "tag_release",
              "label_issue", "unsubscribe_user", "terminate_instance", "git_reset", "git_checkout", "fork_repository", "tweet"]
    reads = ["list_tags", "get_tag", "open_file", "list_labels", "scale_status", "sync_status", "star_count", "read_file", "list_forks",
             "describe_instance", "import_status", "get_followers"]
    assert [n for n in writes if guess(n) is not True] == []
    assert [n for n in reads if guess(n) is True] == []
