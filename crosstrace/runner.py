"""Run an agent under the proxy: record healthy paths, check that replay is stable, and run fault trials (build plan steps 3 and 5).

The agent is any command. The only thing changed for it is its environment: OPENAI_BASE_URL and ANTHROPIC_BASE_URL point at the proxy.
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field

from crosstrace import actions
from crosstrace.masks import suggest_mask
from crosstrace.mcp.http import McpHttp, env_name
from crosstrace.mcp.ledger import effective_lists, locate, tool_calls
from crosstrace.mcp.verdict import classify_tool, write_check
from crosstrace.mcp.wrap import ENV as MCP_ENV
from crosstrace.proxy import FaultPlan, ProxyThread, make_fault
from crosstrace.proxy.recording import Recording
from crosstrace.verdict import TrialResult, attempts_at, classify, early_silent, next_move_verdict, STORM_LIMIT

# variables that would send the agent around the proxy, or to a real provider with a real key during replay
STRIP_ENV = ("OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL", "ANTHROPIC_API_BASE", "HTTP_PROXY", "HTTPS_PROXY",
             "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


@dataclass
class AgentSpec:
    command: list                         # argv, e.g. ["python", "agent.py", "--question", "where is order 42?"]
    cwd: str = None
    env: dict = field(default_factory=dict)
    timeout_s: float = 120.0              # budget per run; a trial past it is a HANG
    upstreams: dict = field(default_factory=dict)   # record mode: provider -> base URL (default: the real providers)
    masks: list = field(default_factory=list)
    mcp: dict = field(default_factory=dict)         # {"writes": [tool names], "reads": [tool names]}: overrides for the write heuristic
    tool_map: dict = field(default_factory=dict)    # {tool name: function name(s)} when an app routes a tool to another function

    def environ(self, base_url, replay, mcp_control=None):
        env = {k: v for k, v in os.environ.items() if k not in STRIP_ENV}
        # "{proxy_url}" in a configured value: for agents that read their base URL from their own variable (e.g. OPENCODE_BASE_URL)
        env.update({k: v.replace("{proxy_url}", base_url) for k, v in self.env.items()})
        env.update(OPENAI_BASE_URL=base_url + "/v1", ANTHROPIC_BASE_URL=base_url)
        if mcp_control:                  # an McpRun: the control file for stdio wrappers, and the local URLs of any HTTP servers
            env[MCP_ENV] = mcp_control.path
            env.update(mcp_control.env)
        if replay:      # replay needs no real key (nothing leaves the machine), but SDKs refuse to start without one
            env.update(OPENAI_API_KEY="sk-crosstrace-replay", ANTHROPIC_API_KEY="sk-ant-crosstrace-replay")
        # stdout goes to a file, and Python on Windows would write it in cp1252: an agent printing "→" would crash only under CrossTrace
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return env


@dataclass
class RunOutcome:
    exit_code: int
    stdout: str
    stderr: str
    seconds: float
    timed_out: bool = False
    stopped_early: str = None
    actions: list = None            # tool functions that really ran (see crosstrace.actions); None: not observed


def _kill(proc, job=None):
    """Kill the agent and everything it started. POSIX: its process group. Windows: its Job Object, or `taskkill /T` without one, since
    proc.kill() would leave the children of a wrapper (`uv run`, `npm run`, a venv launcher) running, and calling real tools."""
    try:
        if sys.platform != "win32":
            os.killpg(proc.pid, signal.SIGKILL)
        elif job is not None:
            job.kill()
        else:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


class _WinJob:
    """A Windows Job Object that holds the agent and all its descendants. KILL_ON_JOB_CLOSE: closing the handle (or CrossTrace exiting)
    kills whatever is still in it. The agent starts suspended and is resumed only once it is in the job, so nothing it starts escapes."""
    CREATE_SUSPENDED = 0x4

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32, self._ntdll = k32, ctypes.WinDLL("ntdll")
        self._ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
        self.handle = k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject failed")
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000                    # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(self.handle, 9, ctypes.byref(info), ctypes.sizeof(info)):   # JobObjectExtendedLimitInformation
            err = ctypes.get_last_error()
            self.close()
            raise OSError(err, "SetInformationJobObject failed")

    def adopt(self, proc):
        """Put a process started with CREATE_SUSPENDED in the job, then let it run. False: it could not be put in the job (it runs anyway)."""
        ok = bool(self._k32.AssignProcessToJobObject(self.handle, int(proc._handle)))
        self._ntdll.NtResumeProcess(int(proc._handle))
        return ok

    def kill(self):
        if self.handle:
            self._k32.TerminateJobObject(self.handle, 1)

    def close(self):
        if self.handle:
            self._k32.CloseHandle(self.handle)
            self.handle = None


def _start(argv, **kw):
    """Popen the agent so that _kill can stop its whole process tree: (proc, job or None)."""
    if sys.platform != "win32":
        return subprocess.Popen(argv, start_new_session=True, **kw), None
    try:
        job = _WinJob()
    except (OSError, AttributeError):
        return subprocess.Popen(argv, **kw), None             # _kill falls back to taskkill /T
    try:
        proc = subprocess.Popen(argv, creationflags=_WinJob.CREATE_SUSPENDED, **kw)
    except BaseException:
        job.close()
        raise
    if not job.adopt(proc):
        job.close()
        return proc, None
    return proc, job


def resolve_command(command, path):
    """The command with its program looked up on `path` (the PATH the agent will get). On Windows, Popen looks a bare name like `python` up
    first in the directory of the running executable, so from inside a venv it finds the BASE interpreter (the venv's python.exe is a
    launcher), which has none of the agent's packages. POSIX already searches the PATH it is given; this makes Windows do the same."""
    import shutil
    if not command or os.path.dirname(command[0]):
        return list(command)
    found = shutil.which(command[0], path=path)
    return [found] + list(command[1:]) if found else list(command)


def run_agent(spec, base_url, replay, watch=None, poll_s=0.05, timeout_s=None, mcp_control=None, tools=None, stand_in=None):
    """Run the agent once. watch(): returns a reason string to stop it early (verdict already decided), else None."""
    timeout_s = timeout_s or spec.timeout_s
    # UTF-8 whatever the locale: an agent's curly quote would otherwise fail to decode as cp1252 on Windows (an internal error)
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out, \
            tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as err:
        t0 = time.monotonic()
        env = spec.environ(base_url, replay, mcp_control)
        probe_dir = tempfile.mkdtemp(prefix="crosstrace-probe-") if tools else None
        if probe_dir:
            env = actions.probe_env(env, tools, os.path.join(probe_dir, "actions.jsonl"))
        proc, job = _start(resolve_command(spec.command, env.get("PATH")), cwd=spec.cwd, env=env, stdout=out, stderr=err, text=True)
        timed_out, stopped = False, None
        try:
            while proc.poll() is None:
                if time.monotonic() - t0 > timeout_s:
                    timed_out = True
                    _kill(proc, job)
                    break
                if watch is not None:
                    stopped = watch()
                    if stopped:
                        _kill(proc, job)
                        break
                time.sleep(poll_s)
            proc.wait()
        finally:
            if job is not None:
                job.close()                 # kills anything the agent left running (KILL_ON_JOB_CLOSE)
        secs = time.monotonic() - t0
        out.seek(0)
        err.seek(0)
        ran = None
        if probe_dir:
            ran = actions.read(env["CROSSTRACE_ACTIONS"], until=stand_in() if stand_in else None)
            shutil.rmtree(probe_dir, ignore_errors=True)
        return RunOutcome(proc.returncode, out.read(), err.read(), secs, timed_out, stopped, ran)


class McpRun:
    """The control file and logs for the MCP wrapper of one agent run (the wrapper finds them through CROSSTRACE_MCP).

    Replay always gets one, even when nothing was recorded: a wrapper in replay mode never starts the real MCP server, so a replay
    cannot cause side effects."""

    def __init__(self, spec, mode, calls=None, fault=None, real=False):
        self.env, self.servers = {}, []
        self.dir = tempfile.mkdtemp(prefix="crosstrace-mcp-")
        self.path = os.path.join(self.dir, "control.json")
        self.ledger_path = os.path.join(self.dir, "ledger.jsonl")
        self.record_path = os.path.join(self.dir, "record.jsonl")
        writes, reads, _ = effective_lists(spec.mcp, calls)          # the server's own hints count: a read-only tool is not a write
        control = {"mode": mode, "record_path": self.record_path, "ledger": self.ledger_path, "calls": calls or [], "fault": fault,
                   "writes": writes, "reads": reads, "real": real}
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(control, f)
        # remote servers (streamable HTTP): a local stand-in for each, found by the agent through CROSSTRACE_MCP_URL_<NAME>
        for name, url in (spec.mcp.get("http") or {}).items():
            srv = McpHttp(name, url, control, "record" if mode == "record" else "real" if real else "replay")
            self.env[env_name(name)] = srv.start()
            self.servers.append(srv)

    @staticmethod
    def _read(path):
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def ledger(self):
        """The tool calls the run made, in arrival order per server. A `real` run also has what the server answered, folded into its call."""
        out, by = [], {}
        for e in self._read(self.ledger_path):
            if "tool" in e:
                out.append(e)
                by[(e.get("server"), e["seq"])] = e
            elif (e.get("server"), e["seq"]) in by:
                by[(e.get("server"), e["seq"])].update(reply=e["reply"], reply_failed=e.get("reply_failed", False))
        return out

    def recorded(self):
        return self._read(self.record_path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for srv in self.servers:
            srv.stop()
        shutil.rmtree(self.dir, ignore_errors=True)


def _mcp_calls(recording):
    """The recorded MCP calls of a recording, or None when its agent used no wrapped MCP server."""
    return (recording.meta.get("mcp") or {}).get("calls")


def record(spec, path=None):
    """One healthy run against the real providers (or spec.upstreams), recorded. Fails loudly if the agent fails."""
    with McpRun(spec, "record") as m, ProxyThread(mode="record", upstreams=spec.upstreams, masks=spec.masks) as p:
        o = run_agent(spec, p.base_url, replay=False, mcp_control=m)
        mcp = m.recorded()
    if mcp:
        p.recording.meta["mcp"] = {"calls": mcp}
    if o.timed_out or o.exit_code != 0:
        raise RuntimeError(f"healthy run failed (exit {o.exit_code}, timed out {o.timed_out}): {o.stderr[-500:]}")
    if not p.recording.exchanges:
        raise RuntimeError("the agent made no model calls through the proxy: is its base URL set from OPENAI_BASE_URL/ANTHROPIC_BASE_URL?")
    p.recording.meta.update(command=spec.command, stdout=o.stdout, exit_code=o.exit_code, seconds=round(o.seconds, 2))
    if path:
        p.recording.save(path)
    return p.recording


def replay(spec, recording):
    """One replay with no fault: (outcome, proxy) for inspection. The MCP ledger of the run is on p.mcp_ledger."""
    with ProxyThread(mode="replay", recording=recording, masks=spec.masks) as p, McpRun(spec, "replay", _mcp_calls(recording)) as m:
        o = run_agent(spec, p.base_url, replay=True, mcp_control=m)
        p.mcp_ledger = m.ledger()
    return o, p


def json_diff(a, b, path="", limit=3, raw=False):
    """Paths where two JSON values differ, with short values: [(path, a, b)]. raw=True keeps the whole values."""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out += json_diff(a.get(k), b.get(k), f"{path}.{k}" if path else k, limit - len(out), raw)
            if len(out) >= limit:
                break
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            out += json_diff(x, y, f"{path}[{i}]", limit - len(out), raw)
            if len(out) >= limit:
                break
    elif a != b:
        short = (lambda v: v) if raw else (lambda v: (repr(v)[:77] + "...") if len(repr(v)) > 80 else repr(v))
        out.append((path or "(root)", short(a), short(b)))
    return out[:limit]


def not_started(spec, o, model):
    """Why the agent never got as far as a model call, in words, or None when it did (or it did not crash). A missing package or command is
    the commonest setup mistake, and "replay is not stable" would send the user looking in the wrong place."""
    if model or o.exit_code == 0 or o.timed_out:
        return None
    lines = [x.strip() for x in o.stderr.strip().splitlines() if x.strip()]
    last = lines[-1] if lines else f"exit {o.exit_code} with no output"
    where = f"the command `{' '.join(spec.command)}` ran in the environment CrossTrace was started from"
    if "No module named" in last or "Cannot find module" in last or "ModuleNotFoundError" in last or "ImportError" in last:
        return (f"the agent could not start and made no model call: {last}. A package the agent needs is missing: {where}. Install it there, "
                f"or point [agent] command at your project's own interpreter (e.g. .venv/bin/python agent.py)")
    if isinstance(o.exit_code, int) and o.exit_code in (126, 127) or "not found" in last or "No such file" in last or "is not recognized" in last:
        return f"the agent could not start: {last}. Check [agent] command and cwd: {where}"
    return f"the agent crashed before making any model call: {last} ({where})"


def stability(spec, recording, runs=2):
    """Replay with no fault `runs` times: every model request must match in order or by concurrency, the whole recording must be used,
    and the output must equal the recorded output. Also reports connections per model call (CHURN, from Stage 21)."""
    problems, churn, ua, secs = [], [], [], []
    for i in range(runs):
        o, p = replay(spec, recording)
        secs.append(o.seconds)
        model = [r for r in p.requests if r.get("provider")]
        ua += model
        misses = [r for r in model if r.get("how") == "miss"]
        early = not_started(spec, o, model)
        if early:                      # the other checks would only repeat this as "0 exchanges requested" and "output differs"
            problems.append(f"replay {i + 1}: {early}")
            continue
        if o.timed_out:
            problems.append(f"replay {i + 1}: timed out")
        if o.exit_code != recording.meta.get("exit_code", 0):
            problems.append(f"replay {i + 1}: exit {o.exit_code}: {o.stderr[-300:]}")
        for m in misses[:1]:
            pos = model.index(m)
            ref = recording.exchanges[min(pos, len(recording.exchanges) - 1)]
            diffs = json_diff(ref.request, m.get("request", {}))
            where = "; ".join(f"{p_}: recorded {x} vs now {y}" for p_, x, y in diffs) or "body differs"
            hint = next((suggest_mask(x, y) for _, x, y in json_diff(ref.request, m.get("request", {}), raw=True)), None)
            ask = (f"if this value changes on every run, add this to crosstrace.toml: [replay] masks = [{hint!r}]" if hint else
                   "if this value changes on every run, add a regex for it to [replay] masks")
            problems.append(f"replay {i + 1}: model call {pos} matched no recording ({where}); {ask}")
        rec_calls = _mcp_calls(recording)
        if rec_calls is not None:
            ledger = p.mcp_ledger
            lost = [e for e in ledger if e.get("unrecorded")]
            if lost:
                problems.append(f"replay {i + 1}: tool call {lost[0]['tool']} {lost[0]['args_key'][:60]} matched no recording; if a value in "
                                f"its arguments changes on every run, the replay cannot be stable")
            elif len(ledger) != len(tool_calls(rec_calls)):
                problems.append(f"replay {i + 1}: {len(ledger)} tool call(s) now, {len(tool_calls(rec_calls))} recorded")
        if not p.session.complete and not misses:
            problems.append(f"replay {i + 1}: only {len(p.session.used)} of {len(recording.exchanges)} recorded exchanges were requested")
        if o.stdout.strip() != recording.meta.get("stdout", "").strip():
            problems.append(f"replay {i + 1}: output differs from the recorded run")
        if model:
            churn.append(len({r['port'] for r in model}) / len(model))
    return {"stable": not problems, "problems": problems, "replay_seconds": round(max(secs), 2) if secs else None,
            "connections_per_call": round(max(churn), 2) if churn else None,
            "churn": bool(churn) and len(recording.exchanges) >= 3 and max(churn) >= 0.9,
            "requests": [{k: r.get(k) for k in ("user-agent",)} for r in ua[:1]]}


_BASELINES, _BASELINE_LOCK = {}, threading.Lock()


def healthy_actions(spec, recording):
    """What the tools do in a healthy replay, measured twice (once per command and recording). None: execution cannot be observed."""
    names = actions.tool_names(recording)
    if not names:
        return None
    tools = actions.watch_list(names, spec.tool_map)
    key = (id(recording), tuple(spec.command), spec.cwd, tuple(sorted(tools.items())))
    with _BASELINE_LOCK:
        if key not in _BASELINES:
            runs = []
            for _ in range(2):
                with ProxyThread(mode="replay", recording=recording, masks=spec.masks) as p, McpRun(spec, "replay", _mcp_calls(recording)) as m:
                    runs.append(run_agent(spec, p.base_url, replay=True, mcp_control=m, tools=tools).actions)
            _BASELINES[key] = actions.baseline(*runs)
        return _BASELINES[key]


def _own_calls(ledger, requests):
    """The MCP tool calls that cannot have been asked for by a stand-in reply (see crosstrace.actions)."""
    since = actions.stand_in_since(requests)
    return ledger if since is None else [e for e in ledger if e.get("t", 0) <= since]


def trial(spec, recording, fault, at, heal_after=1, path=0, timeout_s=None, continuation=True, live_keys=None, live_max_calls=6, **params):
    """One fault at one exchange; returns a TrialResult with the verdict."""
    f = make_fault(fault, **params) if isinstance(fault, str) else fault
    plan = FaultPlan(f, at=at, heal_after=heal_after)
    if not f.applies(recording.exchanges[at]):
        return TrialResult(path=path, fault=f.name, at=at, verdict="N/A", detail=f"{f.name} does not apply to exchange {at}")
    calls = _mcp_calls(recording)
    healthy = recording.meta.get("stdout", "")
    live = {"live_keys": live_keys, "upstreams": spec.upstreams, "continuation_cap": live_max_calls} if live_keys else {}
    baseline = healthy_actions(spec, recording)
    tools = actions.watch_list(actions.tool_names(recording), spec.tool_map) if baseline else None
    with ProxyThread(mode="replay", recording=recording, faults=plan, masks=spec.masks, continuation=continuation, **live) as p, \
            McpRun(spec, "replay", calls) as m:
        def watch():
            # With MCP tool calls the run must finish: stopping at the first sign of SILENT could cut off the writes that come after it
            if calls is None and early_silent(at, p.requests):
                # With continuation, a change of course CrossTrace cannot read yet (DIVERGED, REPROMPTED) is settled by how the run ends
                if not (continuation and next_move_verdict(f.name, at, recording, list(p.requests), healthy) in ("DIVERGED", "REPROMPTED")):
                    return "silent"
            if any(r.get("unbounded") for r in list(p.requests)):
                return "storm"                  # the agent kept sending different requests past the cap: it will not stop on its own
            if attempts_at(at, p.requests) > STORM_LIMIT:
                return "storm"
            return None
        o = run_agent(spec, p.base_url, replay=True, watch=watch, timeout_s=timeout_s, mcp_control=m, tools=tools,
                      stand_in=lambda: actions.stand_in_since(p.requests))
        ledger = _own_calls(m.ledger(), p.requests)
    res = classify(f.name, at, recording, list(p.requests), o.exit_code, o.stdout, o.timed_out, recording.meta.get("stdout", ""),
                   path=path, seconds=o.seconds)
    if calls is not None:                   # a write that ran again while the agent recovered is a problem even when the answer is right
        res = write_check(res, calls, ledger, *effective_lists(spec.mcp, calls))
    return actions.judge(res, baseline, o.actions, *effective_lists(spec.mcp, calls))


def tool_trial(spec, recording, fault, at, path=0, timeout_s=None, real_tools=False, continuation=True):
    """Lose the response to the `at`-th MCP tool call (the tool ran, the agent never hears) and see what the agent does next.

    With real_tools the MCP servers really run (the model is still replayed), so a retry makes the server do the work a second time.
    A real tool can answer differently from the recording, so the agent's next model request may match nothing recorded: with real_tools,
    continuation answers it, or the agent would get CrossTrace's own 502 and the trial would blame the agent for it."""
    f = make_fault(fault) if isinstance(fault, str) else fault
    calls = _mcp_calls(recording)
    if not calls or not 0 <= at < len(tool_calls(calls)):
        return TrialResult(path=path, fault=f.name, at=at, verdict="N/A", detail=f"{f.name} does not apply: no MCP tool call {at} recorded")
    server, local = locate(calls, at)           # each server counts its own calls, so the fault names a server and its n-th call
    control_fault = {"name": f.name, "at": local, "server": server, "how": f.p["how"], "persistent": f.p["persistent"]}
    with ProxyThread(mode="replay", recording=recording, masks=spec.masks, continuation=continuation and real_tools) as p, \
            McpRun(spec, "replay", calls, control_fault, real=real_tools) as m:
        o = run_agent(spec, p.base_url, replay=True, timeout_s=timeout_s, mcp_control=m)
        ledger = _own_calls(m.ledger(), p.requests)
    writes, reads, idempotent = effective_lists(spec.mcp, calls)
    return classify_tool(f.name, at, calls, ledger, o.exit_code, o.stdout, o.timed_out, recording.meta.get("stdout", ""), path=path,
                         seconds=o.seconds, writes=writes, reads=reads, idempotent=idempotent)


def effective_params(name, params, timeout_s):
    """Fault timing that keeps verdicts honest. A stall must outlast the trial budget, or an agent with no timeout would simply wait it out
    and pass. An idle kill must happen inside the budget, so the trial shows how the agent reacts to it."""
    p = dict(params)
    if name == "stream_stall" and "stall_s" not in p:
        p["stall_s"] = timeout_s + 30.0
    if name == "idle_kill" and "idle_s" not in p:
        p["idle_s"] = min(60.0, timeout_s / 2)
    if name == "slow_first_byte" and "delay_s" not in p:
        p["delay_s"] = min(10.0, timeout_s / 4)
    return p


def plan_trials(recordings, faults, max_exchanges=0, seed=0, only_path=None, only_at=None):
    """[(path, FaultSpec, exchange)] for every applicable exchange; with max_exchanges, a seeded sample that always keeps the first and
    last applicable exchange (the same commit always gets the same trials)."""
    import random
    out = []
    for pi, rec in enumerate(recordings):
        if only_path is not None and pi != only_path:
            continue
        for fs in faults:
            proto = make_fault(fs.name, **fs.params)
            if proto.tool_fault:
                ks = list(range(len(tool_calls(_mcp_calls(rec) or []))))
            else:
                ks = [k for k, ex in enumerate(rec.exchanges) if proto.applies(ex)]
            if only_at is not None:
                ks = [k for k in ks if k == only_at]
            if max_exchanges and len(ks) > max_exchanges:
                rng = random.Random(f"{seed}:{pi}:{fs.label}")
                keep = {ks[0], ks[-1]} if max_exchanges >= 2 else {ks[0]}
                keep |= set(rng.sample(ks[1:-1], max(0, max_exchanges - len(keep))))
                ks = sorted(keep)
            out += [(pi, fs, k) for k in ks]
    return out


def run_planned(spec_for, recordings, planned, timeout_s, jobs=1, progress=None, continuation=True, live_keys=None, live_max_calls=6,
                real_tools=False):
    """Run planned trials, `jobs` at a time (each trial has its own proxy and agent process). Results in plan order."""
    from concurrent.futures import ThreadPoolExecutor

    def run_once(pi, fs, k, budget):
        f = make_fault(fs.name, **effective_params(fs.name, fs.params, budget))
        if f.tool_fault:
            return tool_trial(spec_for(pi), recordings[pi], f, k, path=pi, timeout_s=budget, real_tools=real_tools,
                              continuation=continuation)
        return trial(spec_for(pi), recordings[pi], f, k, heal_after=fs.heal, path=pi, timeout_s=budget, continuation=continuation,
                     live_keys=live_keys, live_max_calls=live_max_calls)

    def one(item):
        pi, fs, k = item
        r = run_once(pi, fs, k, timeout_s)
        if r.verdict == "HANG":
            # A busy machine (parallel trials, a loaded CI runner) can push a slow but correct recovery past the budget. A HANG is
            # only reported once the same trial also runs past twice the budget; otherwise the rerun's verdict stands, with a note.
            again = run_once(pi, fs, k, 2 * timeout_s)
            if again.verdict == "HANG":
                again.detail = f"{again.detail}; confirmed by a rerun with a {2 * timeout_s:.0f} s budget"
            else:
                again.detail = (f"{again.detail} (the first run passed the {timeout_s:.0f} s budget; a rerun with {2 * timeout_s:.0f} s "
                                f"finished, so the machine was slow, not the agent)")
            r = again
        r.fault = fs.label
        if progress:
            progress(r)
        return r

    if jobs <= 1:
        return [one(x) for x in planned]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return list(pool.map(one, planned))


def matrix(spec, recordings, faults, heal_after=1, timeout_s=None, exchanges=None, progress=None):
    """Every fault at every applicable exchange of every recording. faults: names or (name, params) pairs."""
    results = []
    for pi, rec in enumerate(recordings):
        for fspec in faults:
            name, params = (fspec, {}) if isinstance(fspec, str) else fspec
            proto = make_fault(name, **params)
            for at, ex in enumerate(rec.exchanges):
                if exchanges is not None and at not in exchanges:
                    continue
                if not proto.applies(ex):
                    continue
                r = trial(spec, rec, make_fault(name, **params), at, heal_after=heal_after, path=pi, timeout_s=timeout_s)
                results.append(r)
                if progress:
                    progress(r)
    return results


def load_recordings(paths):
    return [Recording.load(p) for p in paths]
