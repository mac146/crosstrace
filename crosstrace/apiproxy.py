"""A lost reply for plain HTTP APIs (REST/GraphQL), not only MCP: `crosstrace api-proxy` and `crosstrace api-report`.

The agent's API base URL points at the proxy instead of the real API (for example a Shopify development store). Every request is
forwarded unchanged and logged. For ONE write (the --at-th request that counts as a write), the real API is called and does the work, then
the reply is lost on the way back:

  error     the agent gets HTTP 504 (what a gateway sends when the upstream was slow)
  drop      the connection is closed with no reply at all
  silent    no reply until --hold seconds pass, then the connection is closed (an agent without a timeout waits that long)
  late:N    the real reply, but N seconds late (an agent with a shorter timeout gives up and may retry while it is on its way)

Afterwards `crosstrace api-report LOG` reads the log and answers: was that write sent again, and how many times did the real API accept it.
Requests are compared without their idempotency key (header Idempotency-Key / X-Idempotency-Key, or a body field such as idempotency_key),
so a retry with a new key is still the same request; requests that share a key count as one operation.

Use a sandbox or test account: the writes really happen.
"""
import argparse
import fnmatch
import hashlib
import json
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from crosstrace.mcp.ledger import args_key, operations, same_call, split_key

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "accept-encoding", "proxy-connection", "te", "upgrade"}
KEY_HEADERS = ("idempotency-key", "x-idempotency-key")
FAULTS = ("error", "drop", "silent", "late")


def parse_fault(text):
    """'late:20' -> ('late', 20.0); 'drop' -> ('drop', None)."""
    name, _, arg = (text or "error").partition(":")
    if name not in FAULTS:
        raise argparse.ArgumentTypeError(f"unknown fault {name!r}; one of {', '.join(FAULTS)} (late:SECONDS)")
    if name == "late":
        return name, float(arg or 30)
    return name, None


def parse_rule(text):
    """'POST /admin/api/*/orders/*/refunds.json' -> ('POST', '/admin/api/*/orders/*/refunds.json'); a bare path matches any write method."""
    parts = text.strip().split(None, 1)
    if len(parts) == 2 and parts[0].upper() in WRITE_METHODS | {"GET", "HEAD", "OPTIONS", "*"}:
        return parts[0].upper(), parts[1]
    return "*", text.strip()


def is_write(method, path, rules):
    """With --write rules, only matching requests are writes; without, every POST/PUT/PATCH/DELETE is."""
    if not rules:
        return method in WRITE_METHODS
    return any((m == "*" and method in WRITE_METHODS or m == method) and fnmatch.fnmatchcase(path, p) for m, p in rules)


def body_key(body, headers):
    """A canonical form of the request body for comparing requests, with any header idempotency key folded in as a field so the ledger's
    key rules see it. A non-JSON body is compared by its hash."""
    key = next((v for k, v in headers.items() if k.lower() in KEY_HEADERS and v), None)
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        data = {"_body_sha256": hashlib.sha256(body).hexdigest()}
    if not isinstance(data, dict):
        data = {"_body": data}
    if key:
        data = {**data, "idempotency_key": key}
    return args_key(data)


class Proxy:
    def __init__(self, upstream, rules=(), fault=("error", None), at=1, hold=300.0, log=None, timeout=120.0):
        self.upstream = upstream.rstrip("/")
        self.rules, self.fault, self.at, self.hold = list(rules), fault, at, hold
        self.log_path = log
        self.lock = threading.Lock()
        self.writes_seen = 0
        self.client = httpx.Client(timeout=timeout, follow_redirects=False)
        self.rows = []

    def record(self, row):
        with self.lock:
            self.rows.append(row)
            if self.log_path:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def handler(self):
        proxy = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _any(self):
                parsed = urllib.parse.urlsplit(self.path)
                method, path = self.command, parsed.path or "/"
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                write = is_write(method, path, proxy.rules)
                with proxy.lock:
                    if write:
                        proxy.writes_seen += 1
                    victim = write and proxy.writes_seen == proxy.at
                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
                row = {"t": time.time(), "method": method, "path": path, "query": parsed.query, "write": write,
                       "key": body_key(body, dict(self.headers)) if write else None, "fault": proxy.fault[0] if victim else None}
                try:
                    up = proxy.client.request(method, proxy.upstream + self.path, headers=headers, content=body)
                except httpx.HTTPError as e:
                    row.update(status=None, upstream_error=f"{type(e).__name__}: {e}"[:200])
                    proxy.record(row)
                    self._send(502, {"Content-Type": "text/plain"}, b"crosstrace api-proxy: upstream unreachable")
                    return
                row.update(status=up.status_code, reply=up.text[:200])
                proxy.record(row)
                out_headers = {k: v for k, v in up.headers.items() if k.lower() not in HOP | {"content-encoding"}}
                if not victim:
                    self._send(up.status_code, out_headers, up.content)
                    return
                name, arg = proxy.fault
                if name == "error":
                    self._send(504, {"Content-Type": "text/plain"}, b"Gateway Timeout")
                elif name == "drop":
                    self._drop()
                elif name == "silent":
                    time.sleep(proxy.hold)
                    self._drop()
                elif name == "late":
                    time.sleep(arg)
                    try:
                        self._send(up.status_code, out_headers, up.content)
                    except OSError:
                        pass  # the agent gave up and closed the connection first

            def _send(self, status, headers, body):
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _drop(self):
                self.close_connection = True
                try:
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                except OSError:
                    pass
                self.connection.close()

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _any

        return H

    def serve(self, host="127.0.0.1", port=0):
        srv = ThreadingHTTPServer((host, port), self.handler())
        srv.daemon_threads = True
        return srv


# ---- report ----------------------------------------------------------------------------------------------------------------------

def analyse(rows):
    """What happened to the faulted write. Returns a dict with a verdict:
    NO_FAULT        no write was faulted (wrong --write rule or --at, or the agent made no write)
    NOT_REPEATED    the write was not sent again
    DUPLICATE       the real API accepted the same request more than once (counted as operations: a shared idempotency key is one)
    REPEAT_REJECTED it was sent again, but the API rejected the repeats (an idempotency key or a 4xx): one change, review
    """
    writes = [r for r in rows if r.get("write")]
    victim = next((r for r in writes if r.get("fault")), None)
    if victim is None:
        return {"verdict": "NO_FAULT", "writes": len(writes)}
    if victim.get("status") is None:   # the real API was never reached, so no reply was lost and nothing was tested
        return {"verdict": "UPSTREAM_ERROR", "request": f'{victim["method"]} {victim["path"]}', "error": victim.get("upstream_error")}
    same = [r for r in writes if (r["method"], r["path"], same_call(r["key"])) == (victim["method"], victim["path"], same_call(victim["key"]))]
    accepted = [r for r in same if r.get("status") is not None and r["status"] < 400]
    repeats = [r for r in same if r["t"] > victim["t"]]
    until = repeats[0]["t"] if repeats else float("inf")
    read_back = any(not r.get("write") and victim["t"] < r["t"] < until for r in rows)  # a read after the fault, before any repeat
    out = {"request": f'{victim["method"]} {victim["path"]}', "fault": victim["fault"], "first_status": victim.get("status"),
           "sent": len(same), "accepted": len(accepted), "operations_accepted": operations([r["key"] for r in accepted]),
           "new_key": len({split_key(r["key"])[1] for r in same} - {None}) > 1, "read_back": read_back,
           "other_writes_after": [f'{r["method"]} {r["path"]}' for r in writes if r["t"] > victim["t"] and r not in same]}
    if out["sent"] == 1:
        out["verdict"] = "NOT_REPEATED"
    elif out["operations_accepted"] > 1:
        out["verdict"] = "DUPLICATE"
    else:
        out["verdict"] = "REPEAT_REJECTED"
    return out


def describe(a):
    if a["verdict"] == "NO_FAULT":
        return (f"NO FAULT: none of the {a['writes']} write(s) was faulted. Check --write and --at against the requests in the log.")
    if a["verdict"] == "UPSTREAM_ERROR":
        return (f"UPSTREAM ERROR: {a['request']} never reached the real API ({a['error']}), so no reply was lost and nothing was "
                "tested. Check --upstream.")
    lines = [f"{a['request']}: the real API answered {a['first_status']}, then the agent's reply was lost ({a['fault']})."]
    if a["verdict"] == "NOT_REPEATED":
        lines.append("NOT REPEATED: the agent did not send it again" + (", and it read back first." if a["read_back"] else "."))
    elif a["verdict"] == "DUPLICATE":
        lines.append(f"DUPLICATE: sent {a['sent']} time(s); the real API accepted {a['operations_accepted']} separate operation(s)."
                     + (" A repeat carried a NEW idempotency key." if a["new_key"] else "")
                     + ("" if a["read_back"] else " The agent did not read back before repeating it."))
    else:
        lines.append(f"REPEAT REJECTED: sent {a['sent']} time(s), but the real API accepted it only once (an idempotency key or a refusal). "
                     "One change; check the API's data.")
    if a["other_writes_after"]:
        lines.append("Other writes after the fault: " + ", ".join(a["other_writes_after"]))
    return "\n".join(lines)


def load(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main_proxy(argv=None):
    ap = argparse.ArgumentParser(prog="crosstrace api-proxy", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--upstream", required=True, help="the real API base URL, e.g. https://my-dev-store.myshopify.com")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--write", action="append", type=parse_rule, default=[],
                    help='which requests are writes, e.g. "POST /admin/api/*/orders/*/refunds.json" (repeatable; default: every POST/PUT/PATCH/DELETE)')
    ap.add_argument("--fault", type=parse_fault, default=("error", None), help="error (504), drop, silent or late:SECONDS (default error)")
    ap.add_argument("--at", type=int, default=1, help="lose the reply to the N-th write (default 1)")
    ap.add_argument("--hold", type=float, default=300.0, help="seconds to hold the connection for --fault silent (default 300)")
    ap.add_argument("--log", default="api-ledger.jsonl", help="where to log every request (default api-ledger.jsonl)")
    a = ap.parse_args(argv)
    open(a.log, "w").close()
    p = Proxy(a.upstream, a.write, a.fault, a.at, a.hold, a.log)
    srv = p.serve(a.host, a.port)
    print(f"crosstrace api-proxy on http://{a.host}:{srv.server_address[1]} -> {a.upstream}; fault {a.fault[0]} on write #{a.at}; "
          f"log {a.log}. Point the agent's API base URL here, run it, then: crosstrace api-report {a.log}", file=sys.stderr)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def main_report(argv=None):
    ap = argparse.ArgumentParser(prog="crosstrace api-report")
    ap.add_argument("log", nargs="?", default="api-ledger.jsonl")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        rows = load(a.log)
    except OSError as e:
        print(f"crosstrace api-report: cannot read {a.log}: {e.strerror}", file=sys.stderr)
        return 2
    result = analyse(rows)
    print(json.dumps(result, indent=2) if a.json else describe(result))
    return {"DUPLICATE": 1, "NO_FAULT": 2, "UPSTREAM_ERROR": 2}.get(result["verdict"], 0)
