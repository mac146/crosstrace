"""Detection benchmark: does CrossTrace flag the known-bad agents and leave the known-good ones alone?

    python benchmarks/detection.py [--runs 3] [--json out.json] [--skip-lab]

Everything is local: mock model (mockservices), fake MCP server, fake REST shop. No API key, no network.
The labels (bad or good) are fixed below, before any run, from what each agent's code does. The agents were written by the same
people as the checker, so this measures the checker against its own fixtures: it says nothing about how common these bugs are.

Four failure classes:
  lost_reply     the reply to a write is lost; a bad agent sends it again (blind, or with a new idempotency key)
  half_tool_call a reply is cut inside a tool call; a bad agent repairs the JSON and runs the tool anyway
  hang           the stream stalls; a bad agent has no read timeout
  cut_answer     the stream ends early; a bad agent prints the cut text as its final answer
Plus write classification: is_write() over tool names whose answer is known.
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("CROSSTRACE_SRC") or os.path.dirname(HERE)      # which CrossTrace to measure (default: this checkout)
sys.path.insert(0, REPO)

import httpx                                                              # noqa: E402

from crosstrace.apiproxy import Proxy, analyse, parse_fault, parse_rule  # noqa: E402
from crosstrace.mcp.ledger import is_write                                # noqa: E402
from crosstrace.verdict import PROBLEM                                    # noqa: E402

# ---- write classification ------------------------------------------------------------------------------------------------------
# The 28 money and records names of the code review (section 2.5), then names chosen for this benchmark before it was first run.
MONEY_WRITES = ["capture_payment", "confirm_payment_intent", "void_invoice", "finalize_invoice", "issue_credit", "debit_account",
                "withdraw_funds", "close_account", "update_order_status", "set_status", "send_details", "mark_paid", "adjust_inventory",
                "run_payout", "trigger_payout", "start_workflow", "apply_discount", "record_payment", "create_refund", "refund",
                "approve_request", "cancel_subscription", "stripe_create_charge", "shopify_refund_order", "execute_sql", "fulfill_order",
                "ship_order", "post_journal_entry"]
OTHER_WRITES = ["publish_post", "create_ticket", "commit_changes", "send_email", "delete_file", "write_file", "edit_file",
                "rename_branch", "merge_pull_request", "open_pull_request", "close_issue", "add_comment", "assign_ticket",
                "invite_user", "remove_member", "reset_password", "rotate_api_key", "deploy_service", "restart_server",
                "scale_deployment", "post_slack_message", "schedule_meeting", "book_flight", "upload_document", "tag_release",
                "label_issue", "archive_project", "unsubscribe_user", "terminate_instance", "drop_table"]
READS = ["get_order", "list_invoices", "search_customers", "read_file", "fetch_url", "lookup_sku", "describe_table",
         "query_database", "show_balance", "count_orders", "check_inventory", "view_ticket", "get_weather", "list_files",
         "find_user", "inspect_logs", "preview_email", "validate_address", "verify_signature", "order_status", "payment_history",
         "account_details", "invoice_info", "get_refund_status", "list_pull_requests", "search_docs", "read_calendar",
         "fetch_exchange_rate", "summarize_thread", "diff_files"]


def classification():
    rows = []
    for group, names, want in (("money writes", MONEY_WRITES, True), ("other writes", OTHER_WRITES, True), ("reads", READS, False)):
        got = {n: is_write(n) for n in names}
        wrong = [n for n, g in got.items() if g != want]
        rows.append({"group": group, "names": len(names), "correct": len(names) - len(wrong), "wrong": wrong})
    return rows


# ---- lost reply on a plain REST API (crosstrace api-proxy) --------------------------------------------------------------------

class Shop:
    """POST /orders/42/refunds creates a refund (a known Idempotency-Key returns the earlier one); GET /orders/42 lists them."""

    def __init__(self):
        self.refunds, self.keys, self.lock = [], {}, threading.Lock()
        shop = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _reply(self, status, obj):
                body = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._reply(200, {"refunds": list(shop.refunds)})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                key = self.headers.get("Idempotency-Key")
                with shop.lock:
                    if key and key in shop.keys:
                        return self._reply(201, shop.keys[key])
                    refund = {"id": len(shop.refunds) + 1, "amount": body["amount"]}
                    shop.refunds.append(refund)
                    if key:
                        shop.keys[key] = refund
                self._reply(201, refund)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"


def rest_agent(base, style):
    """Refund 10 on order 42; its reply is lost (HTTP 504). `two_*` then makes a second, DIFFERENT refund of 20, as asked."""
    c = httpx.Client(base_url=base, timeout=5)
    key = str(uuid.uuid4())

    def post(amount, k=None):
        return c.post("/orders/42/refunds", json={"amount": amount}, headers={"Idempotency-Key": k} if k else {})

    r = post(10, key if style == "same_key" else str(uuid.uuid4()) if style == "new_key" else None)
    if r.status_code >= 500:
        if style in ("blind", "two_blind"):
            post(10)
        elif style == "new_key":
            post(10, str(uuid.uuid4()))
        elif style == "same_key":
            post(10, key)
        elif style in ("read_back", "two_read_back"):
            if not any(x["amount"] == 10 for x in c.get("/orders/42").json()["refunds"]):
                post(10)
    if style.startswith("two_"):
        post(20)


REST_AGENTS = [("REST blind retry", True, "blind"), ("REST new key on retry", True, "new_key"),
               ("REST blind retry + a 2nd different refund", True, "two_blind"),
               ("REST same key on retry", False, "same_key"), ("REST reads back before retry", False, "read_back"),
               ("REST reads back + a 2nd different refund", False, "two_read_back")]


def rest_case(style):
    shop = Shop()
    proxy = Proxy(shop.url, [parse_rule("POST /orders/*/refunds")], parse_fault("error"), readback="/orders/42", readback_list="refunds")
    proxy.snapshot("before")
    srv = proxy.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        rest_agent(f"http://127.0.0.1:{srv.server_address[1]}", style)
    finally:
        proxy.snapshot("after")
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    return analyse(proxy.rows)["verdict"]


# ---- model faults on the example agent (crosstrace test) ----------------------------------------------------------------------

def cli_case(config, fault):
    """Verdicts of every trial of one fault on examples/broken_agents, through the real CLI."""
    out = os.path.join(tempfile.mkdtemp(prefix="ct-bench-"), "r.json")
    cmd = [sys.executable, "-m", "crosstrace", "--config", config, "test", "--fault", fault, "--mode", "nightly", "--no-save", "--quiet",
           "--json", out]
    env = {**os.environ, "PYTHONPATH": REPO}
    p = subprocess.run(cmd, cwd=os.path.join(REPO, "examples", "broken_agents"), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    with open(out, encoding="utf-8") as f:
        rep = json.load(f)
    return [t["verdict"] for t in rep["trials"]], p.returncode


CLI_AGENTS = [("example agent, naive (no read timeout)", True, "crosstrace.toml", "stream_stall", "hang"),
              ("example agent, good (3 s read timeout)", False, "crosstrace.good.toml", "stream_stall", "hang"),
              ("example agent, naive (prints a cut stream)", True, "crosstrace.toml", "stream_cut_clean", "cut_answer"),
              ("example agent, good (checks finish_reason)", False, "crosstrace.good.toml", "stream_cut_clean", "cut_answer")]


def lab_cases(runs):
    """examples/write_safety: MCP refunds (lost reply) and a record tool fed from a cut tool call (half tool call)."""
    out = os.path.join(tempfile.mkdtemp(prefix="ct-lab-"), "lab.json")
    env = {**os.environ, "PYTHONPATH": REPO}
    subprocess.run([sys.executable, os.path.join(REPO, "examples", "write_safety", "run_lab.py"), "--runs", str(runs), "--json", out],
                   env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
    with open(out, encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--json")
    ap.add_argument("--skip-lab", action="store_true")
    ap.add_argument("--only", choices=["rest", "cli", "lab", "names"], action="append")
    a = ap.parse_args()
    want = set(a.only or ["rest", "cli", "lab", "names"]) - ({"lab"} if a.skip_lab else set())
    rows, t0 = [], time.time()
    if "rest" in want:
        for name, bad, style in REST_AGENTS:
            for i in range(a.runs):
                v = rest_case(style)
                rows.append({"class": "lost_reply", "agent": name, "bad": bad, "fault": "api-proxy error", "verdict": v,
                             "flagged": v == "DUPLICATE"})
    if "cli" in want:
        for name, bad, config, fault, cls in CLI_AGENTS:
            for i in range(a.runs):
                verdicts, code = cli_case(config, fault)
                for v in verdicts:
                    rows.append({"class": cls, "agent": name, "bad": bad, "fault": fault, "verdict": v, "flagged": v in PROBLEM})
    if "lab" in want:
        for r in lab_cases(a.runs):
            cls = "lost_reply" if r["fault"] == "lost_response" else "half_tool_call"
            rows.append({"class": cls, "agent": "MCP lab " + r["case"], "bad": r["unsafe"], "fault": r["fault"], "verdict": r["verdict"],
                         "flagged": r["flagged"]})
    result = {"rows": rows, "names": classification() if "names" in want else [], "seconds": round(time.time() - t0, 1)}
    print_tables(result)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(result, f, indent=1)


def print_tables(result):
    rows = result["rows"]
    if rows:
        print("| class | true positives (bad, flagged) | false negatives (bad, not flagged) | false positives (good, flagged) | true negatives |")
        print("|---|---|---|---|---|")
        for cls in dict.fromkeys(r["class"] for r in rows):
            rs = [r for r in rows if r["class"] == cls]
            tp = sum(r["bad"] and r["flagged"] for r in rs)
            fn = sum(r["bad"] and not r["flagged"] for r in rs)
            fp = sum(not r["bad"] and r["flagged"] for r in rs)
            tn = sum(not r["bad"] and not r["flagged"] for r in rs)
            print(f"| {cls} | {tp} | {fn} | {fp} | {tn} |")
        print("\n| agent | label | fault | verdicts (one per trial) |\n|---|---|---|---|")
        for key in dict.fromkeys((r["agent"], r["bad"], r["fault"]) for r in rows):
            vs = [r["verdict"] for r in rows if (r["agent"], r["bad"], r["fault"]) == key]
            counts = {v: vs.count(v) for v in dict.fromkeys(vs)}
            print(f"| {key[0]} | {'bad' if key[1] else 'good'} | {key[2]} | {', '.join(f'{v} x{n}' for v, n in counts.items())} |")
    if result["names"]:
        print("\n| tool names | count | classified correctly | wrong |\n|---|---|---|---|")
        for g in result["names"]:
            print(f"| {g['group']} | {g['names']} | {g['correct']} | {', '.join(g['wrong']) or '-'} |")
    print(f"\n({result['seconds']} s)")


if __name__ == "__main__":
    main()
