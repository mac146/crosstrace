"""Before/after: the behaviours this branch changes, measured on two checkouts.

    python benchmarks/compare_main.py --before PATH_TO_MAIN_EXPORT [--after PATH] [--demo-reps 3]

Each probe runs against each checkout in a child process (PYTHONPATH and CROSSTRACE_SRC point at it) and prints one JSON line.
Get an export of main with:  git archive 6aafa2a | tar -x -C /some/dir
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))


def run_cli(src, args, cwd):
    env = {**os.environ, "PYTHONPATH": src, "PATH": os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]}
    return subprocess.run([sys.executable, "-m", "crosstrace"] + args, cwd=cwd, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


# ---- probes (run in the child, with the checkout under test first on sys.path) --------------------------------------------------

def probe_chunked(src):
    """A chunked POST through api-proxy: how many body bytes reach the real API?"""
    import httpx
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from crosstrace.apiproxy import Proxy, parse_fault, parse_rule
    got = []

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            got.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            self.send_response(201); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
    up = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=up.serve_forever, daemon=True).start()
    p = Proxy(f"http://127.0.0.1:{up.server_address[1]}", [parse_rule("POST /x")], parse_fault("error"), at=99)
    srv = p.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    sent = b'{"amount": 129.99, "order": 42}'
    r = httpx.post(f"http://127.0.0.1:{srv.server_address[1]}/x", content=iter([sent[:10], sent[10:]]), timeout=5)
    srv.shutdown(); up.shutdown()
    return f"sent {len(sent)} B chunked, the API got {len(got[0]) if got else 'nothing'} B (HTTP {r.status_code})"


def probe_two_refunds(src):
    sys.path.insert(0, HERE)
    import detection
    return f"verdict {detection.rest_case('two_read_back')} (2 different refunds, the first one's reply lost, read back, not repeated)"


def probe_same_refund_twice(src):
    sys.path.insert(0, HERE)
    import detection
    return f"verdict {detection.rest_case('blind')}"


def probe_ledger(src):
    """Is the text of replies that were not faulted written to the api-proxy log?"""
    import httpx
    sys.path.insert(0, HERE)
    import detection
    from crosstrace.apiproxy import Proxy, parse_fault, parse_rule
    shop = detection.Shop()
    log = os.path.join(tempfile.mkdtemp(), "l.jsonl")
    p = Proxy(shop.url, [parse_rule("POST /orders/*/refunds")], parse_fault("error"), log=log)
    srv = p.serve()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = httpx.Client(base_url=f"http://127.0.0.1:{srv.server_address[1]}", timeout=5)
    c.post("/orders/42/refunds", json={"amount": 1}); c.post("/orders/42/refunds", json={"amount": 2}); c.get("/orders/42")
    srv.shutdown(); shop.srv.shutdown()
    rows = [json.loads(x) for x in open(log, encoding="utf-8")]
    return f"{sum('reply' in r for r in rows)} of {len(rows)} rows keep reply text ({sum('reply' in r for r in rows if not r.get('fault'))} not faulted)"


def probe_bad_content_length(src):
    import socket
    from crosstrace.proxy import ProxyThread
    with ProxyThread(mode="record", upstreams={"openai": "http://127.0.0.1:9"}) as p:
        port = int(p.base_url.rsplit(":", 1)[1].split("/")[0])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n{}")
            reply = b""
            try:
                while chunk := s.recv(4096):
                    reply += chunk
            except OSError as e:
                reply = reply or f"<{type(e).__name__}>".encode()
    return (reply.split(b"\r\n", 1)[0].decode() if reply else "connection closed with no reply")


def probe_nothing_tested(src):
    r = run_cli(src, ["test", "--fault", "lost_response", "--no-save", "--quiet"], os.path.join(src, "examples", "broken_agents"))
    last = [x for x in r.stdout.strip().splitlines() if x.strip()][-1:]
    return f"exit {r.returncode}: {last[0] if last else ''}"


def probe_record_clean(src):
    d = tempfile.mkdtemp(prefix="ct-clean-")
    with open(os.path.join(d, "crosstrace.toml"), "w", encoding="utf-8") as f:
        f.write(f'[agent]\ncommand = [{json.dumps(sys.executable)}, "-c", "import sys; sys.exit(1)"]\ninputs = ["x"]\ntimeout_s = 30\n')
    rec = os.path.join(d, ".crosstrace", "recordings")
    os.makedirs(rec)
    open(os.path.join(rec, "old.json"), "w").write("{}")
    r = run_cli(src, ["record", "--clean"], d)
    return f"exit {r.returncode}, old recordings left: {len(os.listdir(rec))} of 1"


def probe_junit(src):
    out = os.path.join(tempfile.mkdtemp(), "j.xml")
    r = run_cli(src, ["test", "--fault", "stream_cut_clean", "--at", "2", "--no-save", "--quiet", "--junit", out],
                os.path.join(src, "examples", "broken_agents"))
    return f"exit {r.returncode}, XML written: {os.path.exists(out)}"


def probe_winerror6(src, reps):
    """Lines with 'WinError 6' on stderr in the README demo (jobs 4); Windows only."""
    counts = []
    for _ in range(reps):
        r = run_cli(src, ["test", "--no-save", "--quiet"], os.path.join(src, "examples", "broken_agents"))
        counts.append(r.stderr.count("WinError 6"))
    return f"{counts} (exit {r.returncode})"


def probe_readback_zero(src):
    """Accepted twice (two keys), but the read-back counts something else: 0 new items."""
    from crosstrace.apiproxy import analyse
    k1, k2 = '{"amount":1,"idempotency_key":"a1b2c3d4e5f6a7b8"}', '{"amount":1,"idempotency_key":"f0e1d2c3b4a59687"}'
    rows = [{"readback": "before", "path": "/notes", "count": 3, "error": None, "t": 1},
            {"t": 2, "method": "POST", "path": "/refunds", "write": True, "fault": "error", "status": 201, "key": k1},
            {"t": 3, "method": "POST", "path": "/refunds", "write": True, "fault": None, "status": 201, "key": k2},
            {"readback": "after", "path": "/notes", "count": 3, "error": None, "t": 4}]
    return f"verdict {analyse(rows)['verdict']}"


def probe_declared_write(src):
    from crosstrace.mcp.ledger import effective_lists, is_write
    names = ("edit_file", "git_reset", "git_checkout")
    calls = [{"method": "tools/list", "result": {"tools": [{"name": n, "annotations": {"readOnlyHint": False}} for n in names]}}]
    w, r, _ = effective_lists({}, calls)
    return f"{sum(is_write(n, w, r) for n in names)} of 3 counted as writes"


def probe_banner(src):
    d = tempfile.mkdtemp(prefix="ct-banner-")
    with open(os.path.join(d, "crosstrace.toml"), "w", encoding="utf-8") as f:
        f.write(f'[agent]\ncommand = [{json.dumps(sys.executable)}, "-c", "raise SystemExit(1)"]\ninputs = ["x"]\n'
                '[record]\nupstreams = { openai = "http://127.0.0.1:9" }\n')
    r = run_cli(src, ["record"], d)
    return r.stdout.splitlines()[0].split(" against ", 1)[1]


PROBES = ["chunked", "two_refunds", "same_refund_twice", "ledger", "bad_content_length", "nothing_tested", "record_clean", "junit",
          "winerror6", "readback_zero", "declared_write", "banner"]
LABELS = {"chunked": "2.9a chunked request body via api-proxy", "two_refunds": "2.9b read-back, two different refunds",
          "same_refund_twice": "2.9b read-back, the same refund twice", "ledger": "2.9c api-proxy log keeps reply text",
          "bad_content_length": "2.9d `Content-Length: abc` to the model proxy", "nothing_tested": "2.6 `test --fault lost_response` (applies to nothing)",
          "record_clean": "2.9e `record --clean`, agent fails", "junit": "JUnit `--junit`", "winerror6": "2.7 'WinError 6' lines on stderr, demo, per run",
          "readback_zero": "read-back shows 0 new after 2 accepted writes",
          "declared_write": "MCP tools with readOnlyHint false (edit_file, git_reset, git_checkout)",
          "banner": "`record` banner, upstream 127.0.0.1"}


def child(name, reps):
    src = os.environ["CROSSTRACE_SRC"]
    sys.path.insert(0, src)
    fn = globals()[f"probe_{name}"]
    try:
        out = fn(src, reps) if name == "winerror6" else fn(src)
    except Exception as e:                  # a probe that crashes on one checkout is a result too
        out = f"raised {type(e).__name__}: {str(e)[:120]}"
    print(json.dumps(out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--before", required=True)
    ap.add_argument("--after", default=os.path.dirname(HERE))
    ap.add_argument("--demo-reps", type=int, default=3)
    ap.add_argument("--probe")
    ap.add_argument("--only", nargs="+", choices=PROBES, help="run only these probes")
    a = ap.parse_args()
    if a.probe:
        return child(a.probe, a.demo_reps)
    print("| behaviour | main (before) | this branch (after) |\n|---|---|---|")
    for name in a.only or PROBES:
        cells = []
        for src in (a.before, a.after):
            env = {**os.environ, "CROSSTRACE_SRC": os.path.abspath(src), "PYTHONPATH": os.path.abspath(src)}
            r = subprocess.run([sys.executable, os.path.abspath(__file__), "--before", a.before, "--probe", name, "--demo-reps", str(a.demo_reps)],
                               env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=900)
            lines = [x for x in r.stdout.splitlines() if x.startswith('"')]
            cells.append(json.loads(lines[-1]) if lines else f"no result (exit {r.returncode}: {r.stderr.strip()[-150:]})")
        print(f"| {LABELS[name]} | {cells[0]} | {cells[1]} |", flush=True)


if __name__ == "__main__":
    main()
