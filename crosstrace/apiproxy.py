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
import os
import signal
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


def reply_fields(content, faulted, chars):
    """What the ledger keeps of an upstream reply. Replies can hold customer data or tokens, so only the faulted write's reply is kept as
    text (its first `chars` characters, 0 for none); every other reply is kept as its length and sha256, enough to tell replies apart."""
    out = {"reply_bytes": len(content), "reply_sha256": hashlib.sha256(content).hexdigest()}
    if faulted and chars:
        out["reply"] = content.decode("utf-8", "replace")[:chars]
    return out


class Proxy:
    def __init__(self, upstream, rules=(), fault=("error", None), at=1, hold=300.0, log=None, timeout=120.0,
                 readback=None, readback_list=None, readback_headers=None, reply_chars=200):
        self.upstream = upstream.rstrip("/")
        self.reply_chars = reply_chars
        self.rules, self.fault, self.at, self.hold = list(rules), fault, at, hold
        self.log_path = log
        self.lock = threading.Lock()
        self.writes_seen = 0
        self.client = httpx.Client(timeout=timeout, follow_redirects=False)
        self.rows = []
        self.readback, self.readback_list, self.readback_headers = readback, readback_list, dict(readback_headers or {})

    def count_now(self):
        """Read-back: how many items the real API holds now at --readback (a GET on the upstream), e.g. the refunds on one order.
        Returns (count, None) or (None, why)."""
        try:
            r = self.client.get(self.upstream + self.readback, headers=self.readback_headers)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as e:
            return None, f"{type(e).__name__}: {e}"[:200]
        for part in (self.readback_list or "").split("."):
            if part:
                data = data.get(part) if isinstance(data, dict) else None
        if not isinstance(data, list):
            return None, f"no list at {self.readback_list or 'the top level'} of the read-back answer"
        return len(data), None

    def snapshot(self, when):
        """Log the read-back count before the agent runs or after it (no headers are logged: they hold credentials)."""
        if self.readback:
            n, why = self.count_now()
            self.record({"t": time.time(), "readback": when, "path": self.readback, "count": n, "error": why})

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

            def _body(self):
                """The request body: by Content-Length, or decoded from Transfer-Encoding: chunked (forwarded with a Content-Length).
                Raises ValueError with the reason for a body that cannot be read."""
                if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                    out = bytearray()
                    while True:
                        line = self.rfile.readline(1024)
                        try:
                            size = int(line.split(b";", 1)[0].strip(), 16)
                        except ValueError:
                            raise ValueError(f"bad chunk size line {line[:40]!r}")
                        if size == 0:
                            while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):   # trailers
                                pass
                            return bytes(out)
                        chunk = self.rfile.read(size)
                        if len(chunk) < size:
                            raise ValueError("the chunked body ended early")
                        out += chunk
                        self.rfile.readline(1024)                                          # the CRLF after each chunk
                length = (self.headers.get("Content-Length") or "0").strip()
                if not (length.isascii() and length.isdigit()):
                    raise ValueError(f"bad Content-Length {length[:40]!r}")
                n = int(length)
                body = self.rfile.read(n) if n else b""
                if len(body) < n:
                    raise ValueError(f"the body ended after {len(body)} of {n} bytes")
                return body

            def _any(self):
                parsed = urllib.parse.urlsplit(self.path)
                method, path = self.command, parsed.path or "/"
                try:
                    body = self._body()
                except ValueError as e:      # never forward a write whose body was not read whole: the real API would get a different request
                    self.close_connection = True
                    self._send(400, {"Content-Type": "text/plain"}, f"crosstrace api-proxy: unreadable request body: {e}".encode())
                    return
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
                row.update(status=up.status_code, **reply_fields(up.content, victim, proxy.reply_chars))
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
    READBACK_MISMATCH the API accepted the write but the read-back shows nothing new: --readback counts something else (setup)
    """
    snaps = {r["readback"]: r for r in rows if "readback" in r}
    rows = [r for r in rows if "method" in r]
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
    before, after = snaps.get("before", {}).get("count"), snaps.get("after", {}).get("count")
    if before is not None and after is not None:
        # the real data decides: how many items the writes really added, whatever the answers said. Each DIFFERENT request of the faulted
        # write's kind (two refunds of different amounts on one order) may add one item; only items beyond that are duplicates.
        kind = [r for r in writes if (r["method"], r["path"]) == (victim["method"], victim["path"])
                and r.get("status") is not None and r["status"] < 400]
        distinct = max(1, len({same_call(r["key"]) for r in kind}))   # the faulted write may have added its item whatever its status
        out["readback"] = {"path": snaps["before"]["path"], "before": before, "after": after, "new": after - before,
                           "different_requests": distinct}
        if after - before <= 0 and kind:
            # the API accepted a write, yet the list holds nothing new: the read-back does not count what this write creates, so it
            # can decide nothing, and must not turn an accepted repeat into REPEAT_REJECTED
            out["verdict_from_answers"], out["verdict"] = out["verdict"], "READBACK_MISMATCH"
        elif after - before > distinct:
            out["verdict"] = "DUPLICATE"
        elif out["verdict"] == "DUPLICATE":
            out["verdict"] = "REPEAT_REJECTED"   # accepted twice, but only one change exists
    elif snaps:
        out["readback_error"] = next((s.get("error") for s in snaps.values() if s.get("error")), "the read-back after the run is missing")
    return out


def describe(a):
    if a["verdict"] == "NO_FAULT":
        return (f"NO FAULT: none of the {a['writes']} write(s) was faulted. Check --write and --at against the requests in the log.")
    if a["verdict"] == "UPSTREAM_ERROR":
        return (f"UPSTREAM ERROR: {a['request']} never reached the real API ({a['error']}), so no reply was lost and nothing was "
                "tested. Check --upstream.")
    lines = [f"{a['request']}: the real API answered {a['first_status']}, then the agent's reply was lost ({a['fault']})."]
    if a["verdict"] == "READBACK_MISMATCH":
        rb = a["readback"]
        lines.append(f"READ-BACK MISMATCH (setup problem): the real API accepted write(s) of this kind, but the read-back of {rb['path']} "
                     f"shows {rb['new']} new item(s) ({rb['before']} before, {rb['after']} after). It does not list what this write "
                     f"creates, so nothing was decided from the data: check --readback and --readback-list. Counted from the API's "
                     f"answers alone (sent {a['sent']} time(s), {a['operations_accepted']} operation(s) accepted), the verdict would be "
                     f"{a['verdict_from_answers']}.")
        return "\n".join(lines)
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
    if "readback" in a:
        rb = a["readback"]
        lines.append(f"Read-back of {rb['path']}: {rb['before']} item(s) before the run, {rb['after']} after: {rb['new']} new for "
                     f"{rb['different_requests']} different accepted request(s) of this kind "
                     "(this is the real data, and it decides the verdict).")
    elif "readback_error" in a:
        lines.append(f"Read-back failed ({a['readback_error']}): the verdict above counts the API's answers, not its data.")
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
    ap.add_argument("--reply-chars", type=int, default=200, metavar="N",
                    help="characters of the faulted write's reply kept in the log (default 200, 0 for none); every other reply is "
                         "logged only as its length and sha256, because replies can hold customer data")
    ap.add_argument("--readback", help="a GET path on the real API that lists what the write creates, e.g. /orders/42/refunds.json: "
                    "counted before the agent runs and when the proxy stops (Ctrl+C), so the report sees the real data")
    ap.add_argument("--readback-list", help="where the list is in the read-back answer, e.g. refunds (dotted for nested keys)")
    ap.add_argument("--readback-header", action="append", default=[], metavar="NAME=ENV_VAR",
                    help="a header for the read-back, its value read from an environment variable (never logged), "
                         "e.g. X-Shopify-Access-Token=SHOPIFY_ACCESS_TOKEN")
    ap.add_argument("--shopify-order", help="preset for Shopify refunds on one order of a development store: the write is "
                    "POST /admin/api/*/orders/ID/refunds.json, read back with the token in SHOPIFY_ACCESS_TOKEN")
    ap.add_argument("--shopify-version", default="2025-10", help="Shopify Admin API version for the read-back (default 2025-10)")
    a = ap.parse_args(argv)
    if a.shopify_order:
        a.write = a.write or [("POST", f"/admin/api/*/orders/{a.shopify_order}/refunds.json")]
        a.readback = a.readback or f"/admin/api/{a.shopify_version}/orders/{a.shopify_order}/refunds.json"
        a.readback_list = a.readback_list or "refunds"
        a.readback_header = a.readback_header or ["X-Shopify-Access-Token=SHOPIFY_ACCESS_TOKEN"]
    headers = {}
    for spec in a.readback_header:
        name, _, var = spec.partition("=")
        if not var or var not in os.environ:
            ap.error(f"--readback-header {spec}: set the environment variable {var or '(missing)'} first")
        headers[name.strip()] = os.environ[var]
    open(a.log, "w").close()
    p = Proxy(a.upstream, a.write, a.fault, a.at, a.hold, a.log, readback=a.readback, readback_list=a.readback_list,
              readback_headers=headers, reply_chars=max(0, a.reply_chars))
    p.snapshot("before")
    if a.readback and p.rows[-1]["count"] is None:
        ap.error(f"the read-back before the run failed ({p.rows[-1]['error']}); fix --readback or its header first")
    srv = p.serve(a.host, a.port)
    print(f"crosstrace api-proxy on http://{a.host}:{srv.server_address[1]} -> {a.upstream}; fault {a.fault[0]} on write #{a.at}; "
          + (f"read-back {a.readback}: {p.rows[-1]['count']} item(s) now; " if a.readback else "")
          + f"log {a.log}. Point the agent's API base URL here, run it, stop with Ctrl+C, then: crosstrace api-report {a.log}",
          file=sys.stderr)
    def stop(*_):
        raise KeyboardInterrupt
    for name in ("SIGTERM", "SIGBREAK"):      # a kill or Ctrl+Break ends it like Ctrl+C, so the read-back after the run is still taken
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        p.snapshot("after")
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
    return {"DUPLICATE": 1, "NO_FAULT": 2, "UPSTREAM_ERROR": 2, "READBACK_MISMATCH": 2}.get(result["verdict"], 0)
