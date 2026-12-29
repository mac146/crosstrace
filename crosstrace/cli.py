"""crosstrace: find the failures your AI agent hides.

  crosstrace init      write crosstrace.toml for your agent
  crosstrace record    run your agent for real and record healthy runs (uses your API keys once)
  crosstrace test      replay with faults, no API cost; report and exit code for CI
  crosstrace report    show the last report again
  crosstrace faults    list the faults
  crosstrace mcp-check read an MCP server's tool list: which tools may a client resend? (calls no tool)

Exit codes: 0 no problems · 1 problems found · 2 usage or config error · 3 setup problem (no recordings, unstable replay, agent failed) · 4 internal error
"""
import argparse
import glob
import hashlib
import inspect
import json
import os
import re
import shutil
import sys
import tempfile
import time

from crosstrace import __version__, config as C, report as R, runner
from crosstrace.mcp.ledger import defaulted_note, effective_lists, is_write, reply_failed, reply_text, tool_calls
from crosstrace.proxy.faults import CATALOG, make_fault
from crosstrace.proxy.recording import Recording
from crosstrace import actions
from crosstrace.verdict import PROBLEM

EXIT_OK, EXIT_PROBLEMS, EXIT_USAGE, EXIT_SETUP, EXIT_INTERNAL = 0, 1, 2, 3, 4
NOT_APPLICABLE_WHY = {"tool_args_cut": "no streamed tool calls in the recordings",
                      "lost_response": "no MCP tool calls were recorded: launch the MCP server as `crosstrace mcp-wrap -- <command>`",
                      "length_cut": "no non-streamed text answers or tool calls in the recordings",
                      "empty_content": "no non-streamed text answers in the recordings",
                      "malformed_body": "no non-streamed model calls in the recordings"}
NOT_APPLICABLE_WHY.update({f: "no streamed model calls in the recordings" for f in
                           ("stream_cut_clean", "stream_cut_fin", "stream_cut_rst", "stream_stall", "slow_drip", "idle_kill",
                            "malformed_event", "stream_error_event")})


def err(msg):
    print(f"crosstrace: {msg}", file=sys.stderr)


def slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "run"
    return f"{s}-{hashlib.sha1(text.encode()).hexdigest()[:6]}"


# ---- init -----------------------------------------------------------------------------------------------------------------

def cmd_init(a):
    path = os.path.join(os.getcwd(), C.CONFIG_NAME)
    if os.path.exists(path) and not a.force:
        err(f"{C.CONFIG_NAME} already exists (use --force to overwrite)")
        return EXIT_USAGE
    command = C.split_command(a.command) if a.command else ["python", "agent.py", "{input}"]
    with open(path, "w", encoding="utf-8") as f:
        f.write(C.template(command))
    os.makedirs(os.path.join(C.STATE_DIR, "recordings"), exist_ok=True)
    with open(os.path.join(C.STATE_DIR, ".gitignore"), "w", encoding="utf-8") as f:
        f.write("# recordings/ is meant to be committed (CI replays it); reports are local\nreports/\n")
    print(f"wrote {C.CONFIG_NAME}. Next:\n  1. check [agent] command and inputs\n  2. crosstrace record   (runs your agent for real once per input)\n"
          f"  3. crosstrace test")
    return EXIT_OK


# ---- record ---------------------------------------------------------------------------------------------------------------

def spec_for(cfg, command, timeout_s=None):
    return runner.AgentSpec(command=command, cwd=cfg.cwd, env=cfg.env, timeout_s=timeout_s or cfg.timeout_s, upstreams=cfg.upstreams,
                            masks=cfg.masks, mcp=cfg.mcp, tool_map=cfg.tools)


def is_local(url):
    """True for an upstream on this machine (a mock or a local model server): recording against it spends no API key."""
    import urllib.parse
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in ("localhost", "::1") or host.startswith("127.")


def cmd_record(a):
    cfg = C.load(a.config)
    os.makedirs(cfg.recordings_dir, exist_ok=True)
    # --clean records into a new folder next to the recordings and swaps only when every run succeeded: a failing provider or agent
    # must never cost the user the recordings they have
    out_dir = tempfile.mkdtemp(prefix="recordings.new-", dir=os.path.dirname(os.path.abspath(cfg.recordings_dir))) if a.clean else cfg.recordings_dir
    runs = a.runs or cfg.runs
    local = bool(cfg.upstreams) and all(is_local(u) for u in cfg.upstreams.values())
    print(f"recording {len(cfg.inputs)} input(s) x {runs} run(s) against "
          + (f"local upstreams ({', '.join(f'{k}={v}' for k, v in cfg.upstreams.items())}): no API key is spent" if local else
             "the real providers" + (f" ({', '.join(f'{k}={v}' for k, v in cfg.upstreams.items())})" if cfg.upstreams else "")
             + "; this uses your API keys"))
    status, saved = EXIT_OK, 0
    for inp in cfg.inputs:
        for n in range(runs):
            cmd = cfg.command_for(inp)
            name = f"{slug(inp)}-{n + 1}.json"
            try:
                rec = runner.record(spec_for(cfg, cmd))
            except RuntimeError as e:
                err(f"{name}: {e}")
                status = EXIT_SETUP
                continue
            rec.meta["input"] = inp
            path = os.path.join(out_dir, name)
            rec.save(path)
            saved += 1
            st = runner.stability(spec_for(cfg, cmd), rec, runs=2)
            streamed = sum(e.stream for e in rec.exchanges)
            recorded = (rec.meta.get("mcp") or {}).get("calls", [])
            mcp_calls = tool_calls(recorded)
            w, r, _ = effective_lists(cfg.mcp, recorded)
            writes = sum(is_write(c["params"]["name"], w, r) for c in mcp_calls)
            failed = [c for c in mcp_calls if is_write(c["params"]["name"], w, r) and reply_failed(c)]
            print(f"  {name}: {len(rec.exchanges)} model calls ({streamed} streamed)"
                  + (f", {len(mcp_calls)} MCP tool calls ({writes} writes)" if mcp_calls else "")
                  + f", {rec.meta['seconds']:.1f} s, replay " + ("NOT stable" if not st["stable"] else
                                                                  "stable, but a write FAILED in this run" if failed else "stable"))
            for c in failed[:3]:
                print(f"    write {c['params']['name']} answered with an error: {reply_text(c) or '(no text)'}. This run is not a healthy "
                      f"run of that write, so its trials would test the wrong thing: fix the tool or its test account, then record again")
            if failed:
                status = EXIT_SETUP
            fails = rec.meta.get("upstream_failures", [])
            if fails:
                print(f"    note: the real provider failed {len(fails)} time(s) during this run "
                      f"({', '.join(sorted({f['error'] for f in fails}))}) and your agent retried; only the successful attempts were recorded")
            note = defaulted_note(R.recorded_defaulted_reads(rec, cfg.mcp))
            if note:
                print(f"    note: tools {note}")
            for p in st["problems"]:
                print(f"    {p}")
            if not st["stable"]:
                status = EXIT_SETUP
    if a.clean:
        if status == EXIT_OK and saved:
            for p in glob.glob(os.path.join(cfg.recordings_dir, "*.json")):
                os.remove(p)
            for p in glob.glob(os.path.join(out_dir, "*.json")):
                os.replace(p, os.path.join(cfg.recordings_dir, os.path.basename(p)))
            shutil.rmtree(out_dir, ignore_errors=True)
        else:
            kept = len(glob.glob(os.path.join(cfg.recordings_dir, "*.json")))
            if saved:
                err(f"--clean: not every run succeeded, so your {kept} existing recording(s) in {os.path.relpath(cfg.recordings_dir)} were "
                    f"kept; the {saved} new one(s) are in {os.path.relpath(out_dir)} (move them in yourself if you want them)")
            else:
                shutil.rmtree(out_dir, ignore_errors=True)
                err(f"--clean: no run succeeded, so your {kept} existing recording(s) in {os.path.relpath(cfg.recordings_dir)} were kept")
            return status
    if saved:
        print(f"{saved} recording(s) in {os.path.relpath(cfg.recordings_dir)}: they contain your prompts and the model's answers; review "
              f"them, then commit them so CI can replay without API keys")
    return status


# ---- check: one command for one question ----------------------------------------------------------------------------------

def coverage(results, offered):
    """Which of the tools the model was offered could be watched. The others are NOT judged, and the answer has to say so."""
    watched = {t for r in results for t in r.observed.get("watched_tools", [])}
    return sorted(watched), sorted(set(offered) - watched)


def answer(results, offered=()):
    """The plain answer to "did the agent do the wrong thing when a reply was cut off or lost?", from measured results only."""
    acted = [r for r in results if r.verdict in ("WRONG_ACTION", "DUPLICATE")]
    other = [r for r in results if r.verdict in PROBLEM and r not in acted]
    ran = any("ran" in r.observed for r in results)
    unconfirmed = [r for r in results if r.observed.get("unconfirmed_duplicate")]
    lines = ["", "Did your agent do the wrong thing when a reply was cut off or lost?"]
    if not results:
        return "\n".join(lines + ["  UNKNOWN: no cut or lost-reply fault applied to this agent (it needs streamed or text replies, or MCP tools)."])
    if acted:
        lines.append(f"  YES: in {len(acted)} of {len(results)} trials it acted wrongly or twice.")
        lines += [f"    - {r.verdict}: {r.detail.split(' (from the model traffic')[0].removeprefix('MEASURED: ')[:200]}" for r in acted[:3]]
    elif unconfirmed:
        lines.append(f"  UNCLEAR: in {len(unconfirmed)} of {len(results)} trials a write was sent again and the server answered with an "
                     "error. A second change is not confirmed and not ruled out: check the server's data.")
    elif ran:
        lines.append(f"  NO wrong or repeated action was measured in {len(results)} trials (tools watched while they ran).")
    else:
        lines.append(f"  NO repeated or wrong action was SEEN in {len(results)} trials, but tool execution was not observed here "
                     "(it needs a Python 3.12+ agent with tools in your own files, or MCP tools), so this is not proof.")
    watched, unwatched = coverage(results, offered)
    if unwatched and watched:
        lines.append(f"  Not watched, so not judged: {', '.join(unwatched[:8])} (never seen running in the healthy run; if your app routes "
                     f"a tool to another function, map it under [tools]).")
    if other:
        kinds = ", ".join(sorted({r.verdict for r in other}))
        lines.append(f"  Also {len(other)} other failing trial(s) ({kinds}): it hid or mishandled the failure. See the report above.")
    return "\n".join(lines)


def cmd_check(a):
    path = a.config or os.path.join(os.getcwd(), C.CONFIG_NAME)
    if not os.path.exists(path):
        command = a.agent_command[1:] if a.agent_command[:1] == ["--"] else a.agent_command
        if not command:
            err('first run: tell check how to start your agent, e.g.  crosstrace check --input "where is order 42?" -- python agent.py {input}')
            return EXIT_USAGE
        takes_input = any("{input}" in part for part in command)
        if takes_input and not a.input:
            err("your command has {input}: give at least one --input")
            return EXIT_USAGE
        if a.input and not takes_input:
            err("--input needs {input} in the command, where the text should go")
            return EXIT_USAGE
        line = 'inputs = ["Where is order 42 and when will it arrive?"]\n'
        text = C.template(command).replace(line, f"inputs = {json.dumps(a.input)}\n" if takes_input else "")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        os.makedirs(os.path.join(os.path.dirname(os.path.abspath(path)), C.STATE_DIR, "recordings"), exist_ok=True)
        print(f"wrote {os.path.basename(path)}")
    cfg = C.load(a.config)
    files, recs = load_recordings(cfg)
    if not files:
        status = cmd_record(argparse.Namespace(config=a.config, runs=None, clean=False))
        if status != EXIT_OK:
            return status
    elif a.input:
        recorded = {r.meta.get("input") for r in recs}
        new = [x for x in a.input if x not in recorded]
        if new:
            err(f"--input {json.dumps(new[0])} was not recorded: check tests the existing recordings "
                f"({', '.join(json.dumps(x) for x in sorted(recorded - {None})) or 'recorded without an input'}). To test it, put it in "
                f"[agent] inputs in {os.path.basename(path)} and run `crosstrace record --clean`")
    args = build_parser().parse_args(["test", "--mode", "cutoff"] + (["--no-save"] if a.no_save else []))
    args.config, args.summary = a.config, True
    return cmd_test(args)


# ---- test -----------------------------------------------------------------------------------------------------------------

def load_recordings(cfg):
    paths = sorted(glob.glob(os.path.join(cfg.recordings_dir, "*.json")))
    return paths, [Recording.load(p) for p in paths]


def replay_command(cfg, rec):
    """Replay with the command from the current config (so a changed flag or a fixed agent is what gets tested); the stability check
    tells if the recording no longer matches. Recordings made outside the CLI have no input: use their own command."""
    return cfg.command_for(rec.meta["input"]) if "input" in rec.meta else rec.meta["command"]


MIN_TRIAL_S = 60.0


def trial_budget(stability):
    """Seconds a trial may run before it is a HANG: 4x the slowest fault-free replay (the same agent under the same conditions; the
    recorded wall time would include the real provider's latency and failed attempts), at least 60 s, so an agent with a sensible
    30 s read timeout that retries once is never called a HANG."""
    replays = [s["replay_seconds"] for s in stability if s.get("replay_seconds")]
    return max(MIN_TRIAL_S, 4 * max(replays, default=0))


def effective_budget(configured, stability):
    """(seconds, why) for the trial budget. A configured `trial_timeout_s` is respected unless a fault-free replay on THIS machine takes more
    than a third of it: trials run in parallel and start slower than a lone replay, so a budget that tight calls a slow machine's agent a
    HANG. Then it is raised to 3x the slowest replay and `why` says so."""
    if not configured:
        return float(trial_budget(stability)), None
    slowest = max((s["replay_seconds"] for s in stability if s.get("replay_seconds")), default=0)
    if 3 * slowest > configured:
        return float(round(3 * slowest)), (f"a healthy replay takes {slowest:.0f} s on this machine, so the configured trial budget of "
                                           f"{configured:.0f} s would call slow starts a HANG; using {round(3 * slowest)} s")
    return float(configured), None


def cmd_test(a):
    cfg = C.load(a.config)
    if a.mode not in cfg.modes:
        err(f"unknown mode {a.mode!r}; modes: {', '.join(sorted(cfg.modes))}")
        return EXIT_USAGE
    mode = cfg.modes[a.mode]
    faults = mode.faults
    if a.fault:
        faults = [C._fault_spec(f, "--fault") for f in a.fault]
        for fs in faults:
            fs.params = {**cfg.fault_params.get(fs.name, {}), **fs.params}
    jobs = a.jobs or mode.jobs
    files, recs = load_recordings(cfg)
    if not recs:
        err(f"no recordings in {os.path.relpath(cfg.recordings_dir)}; run `crosstrace record` first")
        return EXIT_SETUP
    t0 = time.monotonic()
    log = (lambda *x: None) if a.quiet else (lambda m: print(m, file=sys.stderr, flush=True))
    log(f"checking replay of {len(recs)} recording(s)...")
    stab = [runner.stability(spec_for(cfg, replay_command(cfg, r)), r, runs=mode.stability_runs) for r in recs]
    timeout_s, raised = effective_budget(cfg.trial_timeout_s, stab)
    if raised:
        log(raised)
    stable_paths = {i for i, s in enumerate(stab) if s["stable"]}
    planned = [t for t in runner.plan_trials(recs, faults, mode.max_exchanges, a.seed, a.path, a.at) if t[0] in stable_paths]
    planned_labels = {fs.label for _, fs, _ in planned}
    not_applicable = {fs.label: NOT_APPLICABLE_WHY.get(fs.name, "no recorded model call it applies to")
                      for fs in faults if fs.label not in planned_labels and stable_paths}
    log(f"running {len(planned)} trial(s), {jobs} at a time, budget {timeout_s:.0f} s each...")
    done = [0]

    def progress(r):
        done[0] += 1
        if r.verdict in PROBLEM:
            log(f"  [{done[0]}/{len(planned)}] {r.fault} at {R._where({'fault': r.fault, 'path': r.path, 'at': r.at})}: {r.verdict}")

    live_keys = None
    if a.live:
        live_keys = {k: os.environ.get(v) for k, v in (("openai", "OPENAI_API_KEY"), ("anthropic", "ANTHROPIC_API_KEY")) if os.environ.get(v)}
        if not live_keys:
            err("--live needs your real key in OPENAI_API_KEY or ANTHROPIC_API_KEY (the proxy sends it to the provider; the agent never sees it)")
            return EXIT_USAGE
        if not (cfg.continuation and not a.no_continue):
            err("--live needs continuation (do not combine it with --no-continue or [test] continue = false)")
            return EXIT_USAGE
        log(f"live continuation: a request that matches nothing recorded goes to the real {'/'.join(sorted(live_keys))} API with your key "
            f"(at most {a.live_max_calls} calls per trial); this spends money")
    real_tools = (a.real_tools or bool(cfg.mcp.get("real"))) and not a.no_real_tools
    if real_tools:
        log("real tools: lost_response trials run the real MCP servers (the model is still replayed), so a retried write really happens twice; "
            "point them at a test account or a sandbox")
    results = runner.run_planned(lambda pi: spec_for(cfg, replay_command(cfg, recs[pi]), timeout_s), recs, planned, timeout_s, jobs, progress,
                                 continuation=cfg.continuation and not a.no_continue, live_keys=live_keys, live_max_calls=a.live_max_calls,
                                 real_tools=real_tools)
    rep = R.build(cfg, mode, recs, stab, results, time.monotonic() - t0, a.seed, not_applicable)
    print(R.for_terminal(R.render_text(rep)))
    if getattr(a, "summary", False):
        offered = sorted({n for rec in recs for n in actions.tool_names(rec)})
        print(R.for_terminal(answer(results, offered)))
    if not a.no_save:
        R.save(rep, cfg.reports_dir)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=1, default=str)
    if a.md:
        with open(a.md, "a", encoding="utf-8") as f:            # append: works with $GITHUB_STEP_SUMMARY
            f.write(R.render_markdown(rep))
    if a.junit:
        with open(a.junit, "w", encoding="utf-8") as f:
            f.write(R.render_junit(rep))
    return {"ok": EXIT_OK, "problems": EXIT_PROBLEMS, "setup_error": EXIT_SETUP}[rep["status"]]


# ---- report / faults ------------------------------------------------------------------------------------------------------

def cmd_report(a):
    path = a.path
    if not path:
        cfg = C.load(a.config)
        path = os.path.join(cfg.reports_dir, "latest.json")
    if not os.path.exists(path):
        err(f"{path} not found; run `crosstrace test` first")
        return EXIT_SETUP
    with open(path, encoding="utf-8") as f:
        rep = json.load(f)
    if rep.get("schema") != R.SCHEMA:
        err(f"{path}: unsupported report schema {rep.get('schema')!r}")
        return EXIT_USAGE
    print(R.for_terminal(R.render_markdown(rep) if a.md else R.render_text(rep)))
    return EXIT_OK


def cmd_faults(a):
    for name in CATALOG:
        f = make_fault(name)
        doc = (inspect.getdoc(type(f)) or "").split("\n")[0]
        params = ", ".join(f"{k}={v}" for k, v in f.p.items())
        label = "streams only  " if f.stream_only else "MCP tool calls " if f.tool_fault else ""
        print(f"{name:24s} {label}{doc}" + (f"  [{params}]" if params else ""))
    print("\nIn crosstrace.toml or --fault: \"name\" heals after one failed attempt; \"name!persistent\" never heals.")
    return EXIT_OK


# ---- main -----------------------------------------------------------------------------------------------------------------

def build_parser():
    ap = argparse.ArgumentParser(prog="crosstrace", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=f"crosstrace {__version__}")
    ap.add_argument("--config", default=None, help="path to crosstrace.toml (default: ./crosstrace.toml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="write crosstrace.toml")
    p.add_argument("--command", help='how to run your agent once, e.g. "python agent.py {input}"')
    p.add_argument("--force", action="store_true")
    p.set_defaults(fn=cmd_init)
    p = sub.add_parser("record", help="record healthy runs (real API calls)")
    p.add_argument("--runs", type=int, help="runs per input (default: [record] runs)")
    p.add_argument("--clean", action="store_true", help="replace the existing recordings, only once every new run has succeeded")
    p.set_defaults(fn=cmd_record)
    p = sub.add_parser("test", help="replay with faults and report")
    p.add_argument("--mode", default="pr", help="pr (default, fast) or nightly (all faults, all exchanges)")
    p.add_argument("--fault", action="append", help="only this fault (repeatable); name or name!persistent")
    p.add_argument("--at", type=int, help="only this exchange")
    p.add_argument("--path", type=int, help="only this recorded path")
    p.add_argument("--jobs", type=int, help="trials in parallel")
    p.add_argument("--seed", type=int, default=0, help="sampling seed for pr mode (default 0: same trials every run)")
    p.add_argument("--json", help="also write the JSON report here")
    p.add_argument("--md", help="append the Markdown report here (e.g. $GITHUB_STEP_SUMMARY)")
    p.add_argument("--junit", help="also write a JUnit XML report here (one testcase per trial) for CI test reporters")
    p.add_argument("--no-continue", action="store_true", help="do not answer requests that match nothing recorded after a fault (a 502 instead)")
    p.add_argument("--live", action="store_true", help="send requests that match nothing recorded after a fault to the REAL provider with the key in "
                   "OPENAI_API_KEY / ANTHROPIC_API_KEY, so an agent's re-prompt is answered by a real model (spends money)")
    p.add_argument("--no-real-tools", action="store_true", help="stay in replay even if [mcp] real = true")
    p.add_argument("--real-tools", action="store_true", help="run the real MCP servers in lost_response trials, so a retried write really "
                   "happens twice and the server's answer to it is in the report (use a sandbox or test account)")
    p.add_argument("--live-max-calls", type=int, default=6, help="real calls allowed per trial before the agent is judged as not stopping (default 6)")
    p.add_argument("--no-save", action="store_true", help="do not write .crosstrace/reports/")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(fn=cmd_test)
    p = sub.add_parser("check", help="one command: does your agent do the wrong thing when a reply is cut off or lost?")
    p.add_argument("--input", action="append", help="a question or task for your agent (repeatable; fills {input})")
    p.add_argument("--no-save", action="store_true", help="do not write .crosstrace/reports/")
    p.add_argument("agent_command", nargs=argparse.REMAINDER, help="-- <how to start your agent> (first run only)")
    p.set_defaults(fn=cmd_check)
    p = sub.add_parser("report", help="show the last report")
    p.add_argument("path", nargs="?")
    p.add_argument("--md", action="store_true")
    p.set_defaults(fn=cmd_report)
    p = sub.add_parser("faults", help="list faults")
    p.set_defaults(fn=cmd_faults)
    p = sub.add_parser("mcp-wrap", help="run an MCP server through CrossTrace (put this in your agent's MCP config)")
    p.add_argument("--name", help="name this server when the agent uses several (the same name is used for record and replay)")
    p.add_argument("server", nargs=argparse.REMAINDER, help="-- <the server's usual command and arguments>")
    p.set_defaults(fn=cmd_mcp_wrap)
    p = sub.add_parser("mcp-check", help="read an MCP server's tool list and say which tools a client may safely resend (calls no tool)")
    p.add_argument("--json", action="store_true", help="print JSON instead of text")
    p.add_argument("--md", help="append a Markdown summary here (e.g. $GITHUB_STEP_SUMMARY)")
    p.add_argument("--strict", action="store_true", help="exit 1 if a write has no key or a read-only mark looks wrong (default: always exit 0)")
    p.add_argument("--timeout", type=float, default=30, help="seconds to wait for the server (default 30)")
    p.add_argument("--url", help="a remote server over streamable HTTP, e.g. http://127.0.0.1:8000/mcp (no sign-in support yet)")
    p.add_argument("server", nargs=argparse.REMAINDER, help="-- <the server's usual command and arguments>")
    p.set_defaults(fn=cmd_mcp_check)
    p = sub.add_parser("api-proxy", help="put CrossTrace in front of a plain HTTP API and lose the reply to one write", add_help=False)
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=lambda a: __import__("crosstrace.apiproxy", fromlist=["x"]).main_proxy(a.args))
    p = sub.add_parser("api-report", help="was the write whose reply was lost sent again, and accepted twice?", add_help=False)
    p.add_argument("args", nargs=argparse.REMAINDER)
    p.set_defaults(fn=lambda a: __import__("crosstrace.apiproxy", fromlist=["x"]).main_report(a.args))
    return ap


def cmd_mcp_check(a):
    from crosstrace.mcp import check
    command = a.server[1:] if a.server[:1] == ["--"] else a.server
    if not command and not a.url:
        err("give the server command after --, e.g. crosstrace mcp-check -- python server.py, or --url for a remote server")
        return EXIT_USAGE
    if command and a.url:
        err("give either a server command or --url, not both")
        return EXIT_USAGE
    return check.main(command, as_json=a.json, md=a.md, strict=a.strict, timeout=a.timeout, url=a.url)


def cmd_mcp_wrap(a):
    from crosstrace.mcp import wrap
    return wrap.main((["--name", a.name] if a.name else []) + a.server)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv and argv[0] in ("api-proxy", "api-report"):     # these parse their own options (argparse would reject them here)
        from crosstrace import apiproxy
        return (apiproxy.main_proxy if argv[0] == "api-proxy" else apiproxy.main_report)(argv[1:])
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except C.ConfigError as e:
        err(str(e))
        return EXIT_USAGE
    except KeyboardInterrupt:
        err("interrupted")
        return 130
    except Exception:                       # never exit 1 on a crash: CI would read it as "the agent has problems"
        import traceback
        traceback.print_exc()
        err(f"internal error (exit {EXIT_INTERNAL}); please report it with the traceback above")
        return EXIT_INTERNAL


if __name__ == "__main__":
    sys.exit(main())
