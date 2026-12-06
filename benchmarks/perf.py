"""Performance benchmark: the no-key demo, proxy throughput, per-request overhead, and how much CPU CrossTrace itself uses.

    python benchmarks/perf.py [--reps 3] [--jobs 1 4 8] [--json out.json] [--only demo|proxy]

Everything is local (mockservices + examples/broken_agents). Set CROSSTRACE_SRC to measure another checkout (e.g. an export of main).
"""
import argparse
import contextlib
import io
import json
import os
import statistics
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.environ.get("CROSSTRACE_SRC") or os.path.dirname(HERE)
sys.path.insert(0, REPO)

import httpx                                                    # noqa: E402

from crosstrace import cli, runner                              # noqa: E402
from crosstrace.proxy import ProxyThread                        # noqa: E402
from mockservices.sse_server import serve_in_thread             # noqa: E402


def stats(xs):
    return {"median": round(statistics.median(xs), 4), "min": round(min(xs), 4), "max": round(max(xs), 4), "n": len(xs)}


# ---- the demo from the README (examples/broken_agents, naive agent) ------------------------------------------------------------

def demo_once(jobs):
    """Wall time and CrossTrace's own CPU time (this process, all threads) for one `crosstrace test` of the demo. The agents run as
    child processes, so their CPU is not in process_time: everything else is waiting on them, on the mock model and on budgets."""
    ex = os.path.join(REPO, "examples", "broken_agents")
    out = os.path.join(tempfile.mkdtemp(prefix="ct-perf-"), "r.json")
    runner._BASELINES.clear()
    old = os.getcwd()
    os.chdir(ex)
    try:
        w0, c0 = time.perf_counter(), time.process_time()
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(["--config", os.path.join(ex, "crosstrace.toml"), "test", "--no-save", "--quiet", "--jobs", str(jobs), "--json", out])
        wall, cpu = time.perf_counter() - w0, time.process_time() - c0
    finally:
        os.chdir(old)
    with open(out, encoding="utf-8") as f:
        rep = json.load(f)
    return {"wall": wall, "cpu": cpu, "exit": code, "trials": len(rep["trials"]),
            "trial_seconds": sum(t["seconds"] or 0 for t in rep["trials"])}


def demo(jobs_list, reps):
    # the example's command is `python agent.py`: make `python` this interpreter, which has openai installed
    os.environ["PATH"] = os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"]
    out = {}
    for jobs in jobs_list:
        runs = [demo_once(jobs) for _ in range(reps)]
        out[jobs] = {"wall_s": stats([r["wall"] for r in runs]), "cpu_s": stats([r["cpu"] for r in runs]),
                     "cpu_share": stats([r["cpu"] / r["wall"] for r in runs]), "trials": sorted({r["trials"] for r in runs}),
                     "exit": sorted({r["exit"] for r in runs}), "trial_seconds": stats([r["trial_seconds"] for r in runs])}
        print(f"demo jobs={jobs}: {out[jobs]}", flush=True)
    return out


# ---- the proxy alone -----------------------------------------------------------------------------------------------------------

CHAT = "/v1/chat/completions"


def body(stream):
    return {"model": "m", "stream": stream, "messages": [{"role": "user", "content": "where is order 42?"}]}


def timed_requests(base, stream, n):
    """Seconds per request (client side, a fresh keep-alive client), and the SSE data events of the last one."""
    times, events = [], 0
    with httpx.Client(base_url=base, timeout=30) as c:
        c.post(CHAT, json=body(stream)).read()                               # warm-up: connection and first-request costs
        for _ in range(n):
            t0 = time.perf_counter()
            with c.stream("POST", CHAT, json=body(stream)) as r:
                events = sum(1 for line in r.iter_lines() if line.startswith("data:")) if stream else len(r.read()) and 0
            times.append(time.perf_counter() - t0)
    return times, events


def proxy(reps_small=300, reps_big=30, events=2000):
    out = {}
    big = serve_in_thread(chunks=events, gap_ms=0, tail_ms=0)
    small = serve_in_thread(chunks=5, gap_ms=0, tail_ms=0)
    try:
        up_big, up_small = (f"http://127.0.0.1:{s.server_address[1]}" for s in (big, small))
        # SSE throughput: replay of a recorded stream of `events` events
        with ProxyThread(mode="record", upstreams={"openai": up_big}) as p:
            httpx.post(p.base_url + CHAT, json=body(True), timeout=30).read()
        rec = p.recording
        with ProxyThread(mode="replay", recording=rec) as p:
            t, n = timed_requests(p.base_url, True, reps_big)
        out["replay_stream"] = {"events": n, "seconds": stats(t), "events_per_s": round(n / statistics.median(t)),
                                "bytes": len("".join(rec.exchanges[0].events)) if rec.exchanges[0].events else None}
        t, n = timed_requests(up_big, True, reps_big)
        out["direct_stream"] = {"events": n, "seconds": stats(t), "events_per_s": round(n / statistics.median(t))}
        with ProxyThread(mode="record", upstreams={"openai": up_big}) as p:
            t, n = timed_requests(p.base_url, True, reps_big)
        out["forward_stream"] = {"events": n, "seconds": stats(t), "events_per_s": round(n / statistics.median(t))}
        # per-request overhead: a small request direct, forwarded through the record proxy, and served from a recording
        for stream in (False, True):
            kind = "stream" if stream else "plain"
            direct, _ = timed_requests(up_small, stream, reps_small)
            with ProxyThread(mode="record", upstreams={"openai": up_small}) as p:
                fwd, _ = timed_requests(p.base_url, stream, reps_small)
            with ProxyThread(mode="record", upstreams={"openai": up_small}) as p:
                httpx.post(p.base_url + CHAT, json=body(stream), timeout=30).read()
            with ProxyThread(mode="replay", recording=p.recording) as p2:
                rep, _ = timed_requests(p2.base_url, stream, reps_small)
            out[f"small_{kind}"] = {"direct_ms": stats([x * 1000 for x in direct]), "forwarded_ms": stats([x * 1000 for x in fwd]),
                                    "replayed_ms": stats([x * 1000 for x in rep]),
                                    "forward_overhead_ms": round((statistics.median(fwd) - statistics.median(direct)) * 1000, 3)}
        # starting and stopping a proxy (done once per trial)
        st = []
        for _ in range(50):
            t0 = time.perf_counter()
            with ProxyThread(mode="replay", recording=rec):
                pass
            st.append((time.perf_counter() - t0) * 1000)
        out["proxy_start_stop_ms"] = stats(st)
    finally:
        for s in (big, small):
            s.shutdown(); s.server_close()
    for k, v in out.items():
        print(f"{k}: {v}", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--jobs", type=int, nargs="+", default=[1, 4, 8])
    ap.add_argument("--only", choices=["demo", "proxy"])
    ap.add_argument("--json")
    a = ap.parse_args()
    res = {}
    if a.only in (None, "proxy"):
        res["proxy"] = [proxy() for _ in range(a.reps)]
    if a.only in (None, "demo"):
        res["demo"] = demo(a.jobs, a.reps)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=1)


if __name__ == "__main__":
    main()
