"""Which tool calls are writes, and which writes ran more often than in the healthy run.

A write is a call that changes something outside the agent: send, submit, pay, delete, click. Running a write twice is the failure this
module exists to find, so it also counts writes that the healthy run never made.
"""
import json
import re
from collections import Counter

WRITE_WORDS = {"create", "send", "submit", "pay", "charge", "refund", "delete", "remove", "update", "post", "write", "insert", "book",
               "order", "transfer", "cancel", "publish", "upload", "click", "fill", "type", "set", "add", "save", "approve", "reject",
               "execute", "commit", "push", "merge", "invite", "assign", "move", "rename", "patch", "put", "reply", "email", "purchase",
               # browser tools: a key press can submit a form, a script can do anything, a drag or drop can trigger an action
               "press", "evaluate", "drag", "drop", "unsafe",
               # data and deployment verbs that are never reads
               "upsert", "replace", "overwrite", "truncate", "grant", "revoke", "deploy", "kill",
               # money and records verbs that are rarely nouns
               "capture", "confirm", "void", "finalize", "withdraw", "deposit", "archive", "adjust", "payout", "trigger", "apply", "ship",
               "fulfill", "enable", "disable",
               # version control, accounts and infrastructure verbs that are not nouns ('git_reset', 'rotate_api_key', 'restart_server')
               "edit", "reset", "checkout", "rebase", "revert", "stash", "rollback", "restart", "terminate", "rotate", "unsubscribe",
               "subscribe", "tweet", "retweet", "unfollow", "mkdir", "rmdir", "install", "uninstall", "dispatch", "rerun", "reopen", "dismiss"}
# Verbs that are writes when they START the name, and then win over a trailing read noun ('update_order_status', 'send_details').
# Words that are often nouns are here and not in WRITE_WORDS, so they do not make a write elsewhere in a name ('browser_close',
# 'open_file', 'patient_record'). Write words that double as nouns ('refund', 'order', 'charge') are left out: 'refund_status' is a read.
LEADING_VERBS = (WRITE_WORDS - {"refund", "order", "charge", "transfer", "post", "book", "email", "type", "press", "evaluate", "drag",
                                "drop", "unsafe", "payout", "deposit", "ship"}) | {
    "close", "credit", "debit", "issue", "mark", "run", "start", "record", "sign", "schedule", "file", "process", "reverse", "settle"}
# Nouns as well as verbs: a write when they START the name ('tag_release', 'scale_deployment', 'label_issue'), but a trailing read word
# wins ('sync_status', 'star_count', 'list_tags' stay reads).
WEAK_LEADING = {"tag", "label", "scale", "star", "follow", "fork", "copy", "sync", "import", "store", "remember", "forget", "alter",
                "invoke", "transition", "resolve"}
READ_WORDS = {"get", "list", "read", "search", "find", "lookup", "fetch", "status", "check", "view", "describe", "query", "show", "count",
              "info", "details", "history", "snapshot", "screenshot", "inspect", "preview", "validate", "verify"}


def tokens(name):
    """'refund_status' / 'submitForm' / 'browser-click' -> ['refund', 'status'] / ['submit', 'form'] / ['browser', 'click']."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(name))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def guess(name):
    """What the name says: True (a write), False (a read) or None (nothing: it will be treated as a read)."""
    t = tokens(name)
    if not t:
        return None
    if t[0] in READ_WORDS:
        return False
    if t[0] == "open" and any(w in ("pull", "pr", "issue", "ticket") for w in t[1:]):     # 'open_pull_request' files one; 'open_file' reads
        return True
    if t[0] in LEADING_VERBS:
        return True
    if t[-1] in READ_WORDS:
        return False
    if t[0] in WEAK_LEADING:
        return True
    if any(w in WRITE_WORDS for w in t):
        return True
    return False if any(w in READ_WORDS for w in t) else None


def is_write(name, writes=(), reads=()):
    """Config lists decide first. Otherwise: a read word first ('get_order') makes it a read; a write verb first ('update_order_status')
    a write; a read word last ('refund_status') a read; any other write word a write. An unknown name is treated as a read, so an unknown
    tool never causes a false DUPLICATE; `defaulted_reads` lists those, so the user can say which of them write."""
    if name in writes:
        return True
    if name in reads:
        return False
    return bool(guess(name))


def defaulted_reads(names, writes=(), reads=()):
    """The tools counted as reads only because their names say nothing and no list or server hint names them (sorted, no repeats)."""
    return sorted({n for n in names if n and n not in writes and n not in reads and guess(n) is None})


def defaulted_note(names):
    """One line telling the user which tools were treated as reads by default, or None."""
    if not names:
        return None
    shown = ", ".join(names[:12]) + (f" and {len(names) - 12} more" if len(names) > 12 else "")
    return (f"treated as reads because their names say nothing: {shown}. A read that runs twice is never flagged: list the ones that "
            f"change something under [mcp] writes in crosstrace.toml, e.g. writes = {json.dumps(names[:2])}")


def args_key(arguments):
    """Canonical form of a tool call's arguments: two calls with the same key are the same call."""
    return json.dumps(arguments or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# Argument names that carry an idempotency key. The first group says so by its name. The second is often used that way but is sometimes a
# per-attempt tracing id, or the id of the record being acted on ("approve request REQ-2"). So it decides only when no argument of the
# first group is there, and it stays part of what the call does unless its value looks machine-made.
KEY_FIELDS = {"idempotencykey", "idempotencytoken", "idempotencyid", "dedupekey", "deduplicationid"}
WEAK_KEY_FIELDS = {"clienttoken", "requestid", "clientrequestid"}
IDEMPOTENCY_FIELDS = KEY_FIELDS | WEAK_KEY_FIELDS
# a UUID, a ULID or a long hex string, with or without a word in front ("req_9f86d081884c7d65")
GENERATED = re.compile(r"(?:[A-Za-z]+[-_:])?(?:[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}|[0-9a-fA-F]{16,}|[0-7][0-9A-HJKMNP-TV-Z]{25})")


def split_key(key):
    """(the arguments without their idempotency keys, the key's identity or None) for an args_key string. Only top-level arguments count,
    matched ignoring case, '_' and '-'. An empty value is not a key. A weak field with a value that does not look machine-made can be
    the key, but is also kept in the arguments: two different values may be two different records."""
    try:
        args = json.loads(key)
    except (TypeError, ValueError):
        return key, None
    if not isinstance(args, dict):
        return key, None
    rest, strong, weak = {}, [], []
    for k, v in args.items():
        field = re.sub(r"[_\-]", "", str(k)).lower()
        if field not in IDEMPOTENCY_FIELDS or (field in WEAK_KEY_FIELDS and not (isinstance(v, str) and GENERATED.fullmatch(v))):
            rest[k] = v
        if field in IDEMPOTENCY_FIELDS and v not in (None, "", 0):
            (strong if field in KEY_FIELDS else weak).append((field, json.dumps(v, sort_keys=True)))
    found = tuple(sorted(strong or weak))
    return args_key(rest), found or None


def same_call(key):
    """What a call does, whatever idempotency key it carries: a retry with a new key is still the same call."""
    return split_key(key)[0]


def operations(keys):
    """How many separate operations these calls (args_key strings with one same_call) ask a server for. Calls that share an idempotency key
    are one operation, which is what the key is for (nothing here shows that the server honours it). Every call without a key is its own
    operation, and so is every new key: a retry that makes up a fresh one asks the server to do the work again."""
    found = [split_key(k)[1] for k in keys]
    return len({i for i in found if i is not None}) + sum(1 for i in found if i is None)


def new_key_used(keys):
    """True when the same call was sent under more than one idempotency key."""
    return len({split_key(k)[1] for k in keys} - {None}) > 1


def tool_calls(calls):
    """The recorded tools/call exchanges, in order (the recording also holds initialize, tools/list, ...)."""
    return [c for c in calls if c.get("method") == "tools/call"]


def call_key(call):
    p = call.get("params") or {}
    return p.get("name"), args_key(p.get("arguments"))


def locate(calls, at):
    """(server, index among that server's tool calls) for the `at`-th tool call of a recording. `server` is None for a single unnamed server.
    With several wrapped servers each wrapper process counts only its own calls, so a fault is aimed at one server's n-th call."""
    tc = tool_calls(calls)
    server = tc[at].get("server")
    return server, sum(1 for c in tc[:at] if c.get("server") == server)


def reply_text(resp, limit=160):
    """A short text for a tool call's response (a result or an error), for reports."""
    if not isinstance(resp, dict):
        return ""
    if resp.get("error"):
        text = (resp["error"] or {}).get("message", "") if isinstance(resp["error"], dict) else str(resp["error"])
    else:
        content = (resp.get("result") or {}).get("content") or []
        text = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def reply_failed(resp):
    """True when the server answered a tool call with an error: a protocol error, or a tool result marked isError."""
    if not isinstance(resp, dict):
        return False
    result = resp.get("result")
    return bool(resp.get("error")) or bool(isinstance(result, dict) and result.get("isError"))


def tool_hints(calls):
    """What the server itself says about its tools, from the recorded tools/list: ({read-only tools}, {idempotent tools}).

    Only the two hints that can be trusted are used. readOnlyHint true is an explicit claim that the tool changes nothing, and
    idempotentHint true that repeating it is harmless. destructiveHint is not used: servers send it as true for every tool, navigate and
    hover included (the real Playwright server does), so it says nothing about which ones write."""
    read_only, idempotent = set(), set()
    for c in calls:
        if c.get("method") == "tools/list" and isinstance(c.get("result"), dict):
            for t in c["result"].get("tools") or []:
                ann = t.get("annotations") or {}
                if ann.get("readOnlyHint") is True:
                    read_only.add(t.get("name"))
                if ann.get("idempotentHint") is True:
                    idempotent.add(t.get("name"))
    return read_only, idempotent


def declared_writes(calls):
    """Tools the server explicitly declares as changing something (readOnlyHint false) and not as safe to repeat (idempotentHint not
    true), from the recorded tools/list. A missing readOnlyHint says nothing and is left to the name guess."""
    out = set()
    for c in calls:
        if c.get("method") == "tools/list" and isinstance(c.get("result"), dict):
            for t in c["result"].get("tools") or []:
                ann = t.get("annotations") or {}
                if ann.get("readOnlyHint") is False and ann.get("idempotentHint") is not True:
                    out.add(t.get("name"))
    return out


def effective_lists(config, calls):
    """(writes, reads, idempotent) for a trial: the [mcp] config first, then what the server declares, then the name guess in is_write.

    A tool the config lists under `writes` is always counted, whatever the server claims; one listed under `reads` never is."""
    config = config or {}
    config_reads = set(config.get("reads", []))
    writes = list(config.get("writes", []))
    writes += sorted(t for t in declared_writes(calls or []) if t not in writes and t not in config_reads)
    read_only, idempotent = tool_hints(calls or [])
    reads = list(config.get("reads", [])) + sorted(t for t in read_only if t not in writes)
    return writes, reads, sorted(t for t in idempotent if t not in writes)


def excess_writes(calls, ledger, writes=(), reads=(), idempotent=()):
    """[(tool, args_key, expected, executed)] for every write that was asked for more often than in the healthy run (expected may be 0).

    `expected` and `executed` count operations (see `operations`): repeats under one idempotency key count once, a new key counts again.
    A tool the server declares idempotent is skipped: running it again changes nothing. `args_key` is that of the last such call."""
    # counted per server: two servers may both have a tool called "send" with the same arguments
    expected, executed = {}, {}
    for c in tool_calls(calls):
        tool, key = call_key(c)
        if is_write(tool, writes, reads) and tool not in idempotent:
            expected.setdefault((c.get("server"), tool, same_call(key)), []).append(key)
    for e in ledger:
        if e.get("write") and e["tool"] not in idempotent:
            executed.setdefault((e.get("server"), e["tool"], same_call(e["args_key"])), []).append(e["args_key"])
    out = []
    for group, keys in executed.items():
        before, got = operations(expected.get(group, [])), operations(keys)
        if got > before:
            out.append((group[1], keys[-1], before, got))
    return out
