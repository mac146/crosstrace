"""Runs inside the agent's Python process (loaded through PYTHONPATH as `sitecustomize`). Records which tool functions REALLY ran, with
their arguments. Model traffic can only show what the agent said it called; this shows what executed.

It uses sys.monitoring (PEP 669, Python 3.12+) with LOCAL events: only the code objects of functions named like the tools the model was
offered, in the user's own files (never the standard library or installed packages), are instrumented. Listening globally instead costs
about 2 s of start-up on a LangGraph agent, because CPython then instruments every framework function the first time it runs.
  * the first user module to start (the script itself, which raises no "exec" event) is caught by a short global listen that switches
    itself off right there, before any of its imports run;
  * every module imported after that is seen once, as the import system loads its code (an audit hook would be called for every audit event
    in the process and cost about 0.5 s).
It must never import crosstrace and never break the agent: every failure is silent.
"""
import json
import os
import sys
import time


def _chain():
    """Run the sitecustomize this one shadows (some Linux distributions and tools ship their own)."""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for entry in sys.path:
        path = os.path.join(entry or ".", "sitecustomize.py")
        if os.path.abspath(entry or ".") != here and os.path.isfile(path):
            spec = importlib.util.spec_from_file_location("_shadowed_sitecustomize", path)
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
            return


def _install():
    log, names = os.environ.get("CROSSTRACE_ACTIONS"), os.environ.get("CROSSTRACE_TOOLS")
    if not log or not names or not hasattr(sys, "monitoring"):
        return
    names = json.loads(names)                       # {function name or qualified name ("Shop.refund"): the tool it implements}

    def tool_of(code):
        return names.get(code.co_qualname) or names.get(code.co_name)
    import sysconfig
    library = tuple({os.path.normcase(os.path.abspath(p)) for k, p in sysconfig.get_paths().items() if k in ("stdlib", "platstdlib") and p})
    mon = sys.monitoring
    tool_id = next((i for i in (4, 3, 2) if mon.get_tool(i) is None), None)
    if tool_id is None:
        return

    def write(row):
        with open(log, "a", encoding="utf-8") as f:                    # opened per line: survives the agent being killed mid-run
            f.write(json.dumps(row, sort_keys=True, default=repr) + "\n")

    def users_own(filename):
        if filename.startswith("<"):
            return False
        path = os.path.normcase(os.path.abspath(filename))
        return "site-packages" not in path and "dist-packages" not in path and not path.startswith(library)

    event = mon.events.PY_START

    def watch(code):
        """Instrument every tool function defined anywhere inside this code object (module, class bodies, nested functions)."""
        stack = [code]
        while stack:
            c = stack.pop()
            if tool_of(c):
                mon.set_local_events(tool_id, c, event)
            stack.extend(k for k in c.co_consts if type(k) is type(c))

    def watch_imports():
        from importlib.machinery import SourceFileLoader
        load = SourceFileLoader.get_code

        def get_code(self, fullname):
            code = load(self, fullname)
            try:
                if code is not None and users_own(code.co_filename):
                    watch(code)                                                 # this exact object is what gets executed next
            except Exception:                                                   # noqa: BLE001
                pass
            return code

        SourceFileLoader.get_code = get_code

    def on_start(code, offset):
        if code.co_name == "<module>":                                          # only reachable while the global listen is on
            try:
                if users_own(code.co_filename):
                    watch(code)
                    mon.set_events(tool_id, 0)                                  # global listening off for good
                    return None
            except Exception:                                                   # noqa: BLE001
                pass
            return mon.DISABLE
        tool = tool_of(code)
        if not tool or not users_own(code.co_filename):
            return mon.DISABLE
        try:
            frame = sys._getframe(1)
            count = code.co_argcount + code.co_kwonlyargcount
            extra = bool(code.co_flags & 0x04) + bool(code.co_flags & 0x08)       # *args, **kwargs follow the named ones
            args = {}
            for name in code.co_varnames[:count + extra]:
                if name not in ("self", "cls"):
                    value = frame.f_locals.get(name)
                    text = json.dumps(value, sort_keys=True, default=repr)
                    args[name] = value if len(text) <= 300 else text[:297] + "..."
            write({"tool": tool, "args": json.dumps(args, sort_keys=True, default=repr), "t": time.time()})
        except Exception:                                                       # noqa: BLE001 - observing must never break the agent
            pass

    mon.use_tool_id(tool_id, "crosstrace")
    mon.register_callback(tool_id, event, on_start)
    watch_imports()
    mon.set_events(tool_id, event)
    write({"ready": True})


for _step in (_install, _chain):
    try:
        _step()
    except Exception:                                                           # noqa: BLE001
        pass
