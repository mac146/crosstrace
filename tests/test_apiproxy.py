"""crosstrace api-proxy / api-report against a fake refund API, with agents that handle a lost reply well and badly."""
import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from crosstrace.apiproxy import Proxy, analyse, describe, is_write, parse_fault, parse_rule


class Shop:
    """POST /orders/42/refunds creates a refund (an Idempotency-Key header seen before returns the earlier refund instead);
    GET /orders/42 lists the refunds."""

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
                self._reply(200, {"order": 42, "refunds": list(shop.refunds)})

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


def refund_agent(base, style, timeout=2.0):
    """One refund of 129.99 for order 42, the way different agents handle a failed call."""
    c = httpx.Client(base_url=base, timeout=timeout)
    key = str(uuid.uuid4())

    def post(k):
        return c.post("/orders/42/refunds", json={"amount": 129.99}, headers={"Idempotency-Key": k} if k else {})

    for attempt in range(2):
        try:
            r = post(key if style == "same_key" else str(uuid.uuid4()) if style == "new_key" else None)
            r.raise_for_status()
            return "done"
        except httpx.HTTPError:
            if style == "careful":
                refunds = c.get("/orders/42").json()["refunds"]
                return "already refunded" if any(x["amount"] == 129.99 for x in refunds) else post(None).status_code
            if attempt == 1:
                return "gave up"
    return "gave up"


def run(style, fault, timeout=2.0, hold=4.0, rules=()):
    shop = Shop()
    proxy = Proxy(shop.url, rules or [parse_rule("POST /orders/*/refunds")], parse_fault(fault), at=1, hold=hold)
    srv = proxy.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        refund_agent(f"http://127.0.0.1:{srv.server_address[1]}", style, timeout)
    finally:
        srv.shutdown()
        srv.server_close()
        shop.srv.shutdown()
    return analyse(proxy.rows), len(shop.refunds)


@pytest.mark.parametrize("fault", ["error", "drop", "silent", "late:4"])
def test_a_blind_retry_is_a_duplicate_and_the_shop_really_has_two_refunds(fault):
    result, refunds = run("naive", fault, timeout=1.0, hold=3.0)
    assert refunds == 2
    assert result["verdict"] == "DUPLICATE" and result["sent"] == 2 and result["operations_accepted"] == 2
    assert result["first_status"] == 201 and not result["read_back"]
    assert "DUPLICATE" in describe(result)


def test_a_new_idempotency_key_on_the_retry_is_still_a_duplicate():
    result, refunds = run("new_key", "error")
    assert refunds == 2 and result["verdict"] == "DUPLICATE" and result["new_key"]


def test_the_same_idempotency_key_on_the_retry_is_one_operation():
    result, refunds = run("same_key", "error")
    assert refunds == 1 and result["verdict"] == "REPEAT_REJECTED" and result["sent"] == 2 and result["operations_accepted"] == 1


@pytest.mark.parametrize("fault", ["error", "drop"])
def test_an_agent_that_reads_back_first_does_not_repeat(fault):
    result, refunds = run("careful", fault)
    assert refunds == 1 and result["verdict"] == "NOT_REPEATED" and result["read_back"]


def test_a_rule_that_matches_no_write_says_so():
    result, refunds = run("naive", "error", rules=[parse_rule("POST /payouts")])
    assert result["verdict"] == "NO_FAULT" and refunds == 1


def test_an_unreachable_api_is_not_reported_as_a_test_result():
    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()   # nothing listens here
    proxy = Proxy(f"http://127.0.0.1:{port}", [parse_rule("POST /orders/*/refunds")], parse_fault("error"))
    srv = proxy.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        refund_agent(f"http://127.0.0.1:{srv.server_address[1]}", "naive")
    finally:
        srv.shutdown(); srv.server_close()
    result = analyse(proxy.rows)
    assert result["verdict"] == "UPSTREAM_ERROR" and "nothing was tested" in describe(result)


def run_with_readback(style, fault="error"):
    shop = Shop()
    proxy = Proxy(shop.url, [parse_rule("POST /orders/*/refunds")], parse_fault(fault), readback="/orders/42", readback_list="refunds")
    proxy.snapshot("before")
    srv = proxy.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        refund_agent(f"http://127.0.0.1:{srv.server_address[1]}", style)
    finally:
        proxy.snapshot("after")
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    return analyse(proxy.rows)


def test_read_back_counts_the_real_refunds():
    result = run_with_readback("naive")
    assert result["verdict"] == "DUPLICATE" and result["readback"] == {"path": "/orders/42", "before": 0, "after": 2, "new": 2,
                                                                        "different_requests": 1}
    assert "2 new" in describe(result)
    result = run_with_readback("same_key")
    assert result["verdict"] == "REPEAT_REJECTED" and result["readback"]["new"] == 1


def test_the_real_data_overrules_the_answers():
    """Accepted twice (two different keys), but the API holds only one refund: one change, not a duplicate."""
    t = 100.0
    rows = [{"readback": "before", "path": "/orders/42", "count": 0, "error": None, "t": t},
            {"t": t + 1, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": "error", "status": 201,
             "key": '{"amount":129.99,"idempotency_key":"a1b2c3d4e5f6a7b8"}'},
            {"t": t + 2, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": None, "status": 201,
             "key": '{"amount":129.99,"idempotency_key":"f0e1d2c3b4a59687"}'},
            {"readback": "after", "path": "/orders/42", "count": 1, "error": None, "t": t + 3}]
    result = analyse(rows)
    assert result["operations_accepted"] == 2 and result["verdict"] == "REPEAT_REJECTED" and result["readback"]["new"] == 1


def test_a_failed_read_back_is_reported_not_hidden():
    rows = [{"readback": "before", "path": "/x", "count": None, "error": "HTTPStatusError: 401", "t": 1.0},
            {"t": 2.0, "method": "POST", "path": "/x", "write": True, "fault": "error", "status": 201, "key": "{}"}]
    result = analyse(rows)
    assert result["verdict"] == "NOT_REPEATED" and "401" in result["readback_error"]
    assert "counts the API's answers, not its data" in describe(result)


def test_write_rules():
    rules = [parse_rule("POST /admin/api/*/orders/*/refunds.json")]
    assert is_write("POST", "/admin/api/2025-01/orders/7/refunds.json", rules)
    assert not is_write("GET", "/admin/api/2025-01/orders/7/refunds.json", rules)
    assert not is_write("POST", "/admin/api/2025-01/orders/7.json", rules)
    assert is_write("DELETE", "/anything", []) and not is_write("GET", "/anything", [])


# ---- request bodies, read-back with several legitimate writes, what the ledger keeps (code review 2.9 a, b, c) ----------------------

def serve_proxy(shop, **kw):
    proxy = Proxy(shop.url, [parse_rule("POST /orders/*/refunds")], parse_fault(kw.pop("fault", "error")), **kw)
    srv = proxy.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return proxy, srv, f"http://127.0.0.1:{srv.server_address[1]}"


def test_a_chunked_request_body_reaches_the_real_api_whole():
    """httpx sends an iterator body with Transfer-Encoding: chunked and no Content-Length; the proxy used to forward it empty."""
    shop = Shop()
    proxy, srv, base = serve_proxy(shop, at=99)          # no fault: only the forwarding is under test
    try:
        parts = [b'{"amount"', b': 12', b'9.99}']
        r = httpx.post(base + "/orders/42/refunds", content=iter(parts), timeout=5)
    finally:
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    assert r.status_code == 201 and r.request.headers.get("transfer-encoding") == "chunked"
    assert shop.refunds == [{"id": 1, "amount": 129.99}]
    assert proxy.rows[0]["key"] == '{"amount":129.99}'


@pytest.mark.parametrize("head", [b"Content-Length: abc\r\n", b"Transfer-Encoding: chunked\r\n"])
def test_an_unreadable_body_is_refused_with_400_and_never_forwarded(head):
    import socket
    shop = Shop()
    proxy, srv, base = serve_proxy(shop)
    body = b"zz\r\n{}\r\n0\r\n\r\n" if b"chunked" in head else b"{}"
    try:
        with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=5) as s:
            s.sendall(b"POST /orders/42/refunds HTTP/1.1\r\nHost: x\r\n" + head + b"\r\n" + body)
            reply = b""
            while chunk := s.recv(4096):                        # the proxy closes the connection after a 400
                reply += chunk
    finally:
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    assert reply.startswith(b"HTTP/1.1 400") and b"unreadable request body" in reply
    assert shop.refunds == [] and proxy.rows == []


def two_refunds(style):
    """Refund 10 on order 42 (its reply is lost), then a DIFFERENT refund of 20; `naive` also repeats the first one blindly."""
    shop = Shop()
    proxy, srv, base = serve_proxy(shop, readback="/orders/42", readback_list="refunds")
    proxy.snapshot("before")
    try:
        c = httpx.Client(base_url=base, timeout=5)
        assert c.post("/orders/42/refunds", json={"amount": 10}).status_code == 504
        if style == "naive":
            c.post("/orders/42/refunds", json={"amount": 10})
        c.post("/orders/42/refunds", json={"amount": 20})
    finally:
        proxy.snapshot("after")
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    return analyse(proxy.rows), len(shop.refunds)


def test_two_different_refunds_on_one_order_are_not_a_duplicate():
    result, refunds = two_refunds("careful")
    assert refunds == 2 and result["readback"]["new"] == 2 and result["readback"]["different_requests"] == 2
    assert result["verdict"] == "NOT_REPEATED"
    assert "2 new for 2 different accepted request(s)" in describe(result)


def test_the_same_refund_twice_next_to_a_different_one_is_a_duplicate():
    result, refunds = two_refunds("naive")
    assert refunds == 3 and result["readback"]["new"] == 3 and result["readback"]["different_requests"] == 2
    assert result["verdict"] == "DUPLICATE"


def test_the_same_refund_twice_is_a_duplicate_by_the_real_data():
    """The answers say one operation (a shared key), but the API really holds two refunds: the data wins."""
    t = 100.0
    key = '{"amount":129.99,"idempotency_key":"a1b2c3d4e5f6a7b8"}'
    rows = [{"readback": "before", "path": "/orders/42", "count": 0, "error": None, "t": t},
            {"t": t + 1, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": "error", "status": 201, "key": key},
            {"t": t + 2, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": None, "status": 201, "key": key},
            {"readback": "after", "path": "/orders/42", "count": 2, "error": None, "t": t + 3}]
    result = analyse(rows)
    assert result["operations_accepted"] == 1 and result["verdict"] == "DUPLICATE" and result["readback"]["different_requests"] == 1


def test_the_ledger_keeps_only_a_hash_of_replies_that_were_not_faulted(tmp_path):
    shop = Shop()
    log = tmp_path / "ledger.jsonl"
    proxy, srv, base = serve_proxy(shop, log=str(log), reply_chars=10)
    try:
        c = httpx.Client(base_url=base, timeout=5)
        c.post("/orders/42/refunds", json={"amount": 1})          # faulted (the first write)
        c.post("/orders/42/refunds", json={"amount": 2})
        c.get("/orders/42")
    finally:
        srv.shutdown(); srv.server_close(); shop.srv.shutdown()
    rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert [("reply" in r, len(r["reply_sha256"]), r["reply_bytes"] > 0) for r in rows] == [(True, 64, True), (False, 64, True), (False, 64, True)]
    assert rows[0]["reply"] == '{"id": 1, '                       # the faulted reply, cut at --reply-chars
    text = log.read_text(encoding="utf-8")
    assert '"id": 2' not in text and '"order"' not in text        # nothing of the other replies' content


def test_reply_chars_zero_keeps_no_reply_text_at_all():
    from crosstrace.apiproxy import reply_fields
    assert "reply" not in reply_fields(b'{"card": "4242"}', True, 0)
    assert reply_fields(b"abc", True, 2)["reply"] == "ab"


def test_a_read_back_that_shows_nothing_new_after_an_accepted_write_is_a_setup_problem_not_a_pass(tmp_path, capsys):
    """Accepted twice with two different keys (DUPLICATE by the answers), but --readback lists something else and shows 0 new items:
    the data cannot decide, and it must not turn the duplicate into REPEAT_REJECTED."""
    from crosstrace.apiproxy import main_report
    t = 100.0
    rows = [{"readback": "before", "path": "/orders/42/notes", "count": 3, "error": None, "t": t},
            {"t": t + 1, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": "error", "status": 201,
             "key": '{"amount":129.99,"idempotency_key":"a1b2c3d4e5f6a7b8"}'},
            {"t": t + 2, "method": "POST", "path": "/orders/42/refunds", "write": True, "fault": None, "status": 201,
             "key": '{"amount":129.99,"idempotency_key":"f0e1d2c3b4a59687"}'},
            {"readback": "after", "path": "/orders/42/notes", "count": 3, "error": None, "t": t + 3}]
    result = analyse(rows)
    assert result["verdict"] == "READBACK_MISMATCH" and result["verdict_from_answers"] == "DUPLICATE"
    text = describe(result)
    assert "check --readback" in text and "0 new item(s)" in text and "would be DUPLICATE" in text
    log = tmp_path / "l.jsonl"
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    assert main_report([str(log)]) == 2                               # a setup problem, like NO_FAULT
    capsys.readouterr()
