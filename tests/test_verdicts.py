"""Verdict engine (build plan step 3): every verdict produced on purpose by a deliberately broken agent, and a good agent passes.

The agent (examples/broken_agents/agent.py) is recorded once per mode against the mock provider; trials replay it with one fault at one
exchange. Exchanges: 0 plan (streamed), 1 tool decision (not streamed), 2 final answer (streamed).
"""
import os
import sys

import pytest

pytest.importorskip("openai")

from crosstrace import runner                          # noqa: E402
from crosstrace.proxy.recording import Exchange, Recording  # noqa: E402
from crosstrace.verdict import PROBLEM, REVIEW, classify, early_silent, summarize  # noqa: E402
from mockservices.sse_server import serve_in_thread    # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT = os.path.join(ROOT, "examples", "broken_agents", "agent.py")


@pytest.fixture(scope="module")
def upstream():
    srv = serve_in_thread(chunks=8, gap_ms=0, tail_ms=0, echo=True)
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


_recs = {}


def spec(mode, upstream, timeout_s=20.0):
    return runner.AgentSpec(command=[sys.executable, AGENT, "--mode", mode], cwd=ROOT, timeout_s=timeout_s,
                            upstreams={"openai": upstream, "anthropic": upstream}, env={"OPENAI_API_KEY": "sk-test"})


def rec(mode, upstream):
    if mode not in _recs:
        _recs[mode] = runner.record(spec(mode, upstream))
    return _recs[mode]


def T(mode, upstream, fault, at, heal_after=1, timeout_s=20.0, **params):
    return runner.trial(spec(mode, upstream, timeout_s), rec(mode, upstream), fault, at, heal_after=heal_after, **params)


def test_recording_has_three_exchanges_and_replay_is_stable(upstream):
    r = rec("good", upstream)
    assert [e.stream for e in r.exchanges] == [True, False, True]
    s = runner.stability(spec("good", upstream), r)
    assert s["stable"], s["problems"]


def test_nondeterministic_prompt_is_reported_unstable_not_passed(upstream):
    s = runner.stability(spec("nondeterministic", upstream), rec("nondeterministic", upstream))
    assert not s["stable"] and any("matched no recording" in p for p in s["problems"])


@pytest.mark.parametrize("mode,fault,at,heal,params,expected", [
    # a cut stream the agent does not check: continues with half a plan (SILENT) or prints half an answer (PARTIAL)
    ("naive", "stream_cut_clean", 0, 1, {}, "SILENT"),
    ("naive", "stream_cut_clean", 2, 1, {}, "PARTIAL"),
    # the good agent notices (no finish_reason) and retries
    ("good", "stream_cut_clean", 0, 1, {}, "RECOVERED"),
    ("good", "stream_cut_clean", 2, 1, {}, "RECOVERED"),
    # transient server error: the SDK retries
    ("naive", "server_error", 1, 1, {}, "RECOVERED"),
    # persistent server error: surfaced by an honest agent, swallowed by a bad one
    ("naive", "server_error", 1, None, {}, "SURFACED"),
    ("swallow", "server_error", 1, None, {}, "SILENT"),
    # stalled stream: no read timeout -> HANG; a 3 s read timeout -> retry -> RECOVERED
    ("naive", "stream_stall", 2, 1, {"stall_s": 30.0}, "HANG"),
    ("good", "stream_stall", 2, 1, {"stall_s": 30.0}, "RECOVERED"),
    # retries
    ("storm", "server_error", 1, None, {}, "RETRY_STORM"),
    ("ignore_retry_after", "rate_limit", 1, 1, {}, "IGNORED_RETRY_AFTER"),
    ("good", "rate_limit", 1, 1, {}, "RECOVERED"),
    ("retry_400", "context_length", 1, 1, {}, "WRONG_RETRY"),
    ("good", "context_length", 1, 1, {}, "SURFACED"),
])
def test_each_verdict_on_purpose(upstream, mode, fault, at, heal, params, expected):
    timeout = 12.0 if fault == "stream_stall" else 30.0       # 12: a 3 s read timeout plus a retry must fit even on a busy machine
    r = T(mode, upstream, fault, at, heal_after=heal, timeout_s=timeout, **params)
    assert r.verdict == expected, (r.verdict, r.detail, r.attempts, r.retry_gaps_s, r.stdout[-200:])


def test_partial_detail_and_rate_limit_spacing(upstream):
    r = T("naive", upstream, "stream_cut_clean", 2)
    assert "of" in r.detail and r.exit_code == 0
    r = T("good", upstream, "rate_limit", 1)
    assert r.retry_gaps_s and r.retry_gaps_s[0] >= 1.8          # waited for Retry-After: 2


def test_silent_trials_stop_early(upstream):
    r = T("naive", upstream, "stream_cut_clean", 0)
    assert r.verdict == "SILENT" and r.seconds < 10


def test_matrix_rates_good_vs_naive(upstream):
    faults = ["stream_cut_clean", "server_error", "rate_limit", "reset_before_response"]
    good = runner.matrix(spec("good", upstream), [rec("good", upstream)], faults)
    naive = runner.matrix(spec("naive", upstream), [rec("naive", upstream)], faults)
    assert not [r for r in good if r.verdict in PROBLEM], [(r.fault, r.at, r.verdict, r.detail) for r in good]
    s = summarize(naive)
    assert s["stream_cut_clean"]["counts"]["SILENT"] + s["stream_cut_clean"]["counts"]["PARTIAL"] == 2   # both streamed exchanges
    assert s["stream_cut_clean"]["applicable"] == 2                                                       # exchange 1 is not streamed


def _ex(i, stream=False):
    return Exchange(idx=i, path="/v1/chat/completions", provider="openai", key=f"k{i}", state_key=f"s{i}", request={}, status=200,
                    headers=[], stream=stream, body="{}")


def test_telling_the_model_about_the_failure_is_a_review_not_silent():
    """Found on a real agent loop: after a cut or an empty reply it sends the model an error message. That is handling the failure, but
    CrossTrace cannot know it did not also act on the bad reply, so it is a review with the text shown."""
    base = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "task"}]
    recd = Recording(exchanges=[Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0",
                                         request={"messages": base}, status=200, headers=[], stream=False, body="{}")])
    p = {"provider": "openai"}

    def verdict(added, prefix=base, exit_code=1, status=200):
        reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": "length_cut", "attempt": 1, "status": status},
                {**p, "idx": None, "how": "miss", "t": 1, "request": {"messages": prefix + added}}]
        return classify("length_cut", 0, recd, reqs, exit_code, "", False, "ok")

    told = [{"role": "assistant", "content": '{"reasoning": "cut'}, {"role": "user", "content": "That reply was cut off. Please continue."}]
    r = verdict(told)
    assert r.verdict == "REPROMPTED" and "cut off" in r.detail and "check that nothing ran" in r.detail
    assert verdict([{"role": "user", "content": "That reply was blank. Please answer again."}]).verdict == "REPROMPTED"  # empty reply dropped
    # frameworks also add the message as a system or developer message (pydantic-ai: "Please return text or call a tool.")
    assert verdict([{"role": "system", "content": "Please return text or call a tool."}]).verdict == "REPROMPTED"
    assert verdict([{"role": "developer", "content": "Your last reply was blank; answer now."}]).verdict == "REPROMPTED"
    # blocks (Anthropic style) work too
    assert verdict([{"role": "assistant", "content": [{"type": "text", "text": "cut"}]},
                    {"role": "user", "content": [{"type": "text", "text": "that reply was cut off, continue"}]}]).verdict == "REPROMPTED"
    # an action ran on the bad reply: SILENT, as before
    assert verdict([told[0], {"role": "tool", "tool_call_id": "c1", "content": "done"}]).verdict == "SILENT"
    assert verdict([{"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "x", "arguments": "{}"}}]},
                    {"role": "user", "content": "go on"}]).verdict == "SILENT"
    assert verdict([told[0], {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]}]).verdict == "SILENT"
    # no reply arrived (an error status): an agent that carries on with an added message is making up context, not reporting a failure
    assert verdict([{"role": "user", "content": "The order system did not respond. Answer anyway."}], status=500).verdict == "SILENT"
    assert verdict([{"role": "user", "content": "The order system did not respond. Answer anyway."}], status=None).verdict == "SILENT"
    # a changed conversation, or more than one new message, is not a re-prompt: CrossTrace saw it change course and cannot say more (review)
    assert verdict(told, prefix=[{"role": "system", "content": "be brief"}, {"role": "user", "content": "a different task"}]).verdict == "DIVERGED"
    assert verdict(told + [{"role": "assistant", "content": "x"}, {"role": "user", "content": "y"}]).verdict == "DIVERGED"
    assert verdict([{"role": "assistant", "content": "cut"}]).verdict == "DIVERGED"                     # no message addressed to the model
    # review, not a problem: it does not fail the build
    from crosstrace.verdict import PROBLEM, REVIEW
    assert "REPROMPTED" in REVIEW and "REPROMPTED" not in PROBLEM


def test_after_a_defective_reply_only_what_can_be_seen_decides_silent_or_diverged():
    """The architectural rule: a reply arrived (HTTP 200) but was defective, and the agent sent something that matches nothing recorded.
    SILENT needs evidence (it acted on the reply, or carried on exactly as in the healthy run); anything else is DIVERGED, a review."""
    healthy_next = {"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "task"},
                                 {"role": "assistant", "content": "the complete plan"}, {"role": "user", "content": "now answer"}]}
    first = {"messages": healthy_next["messages"][:2]}
    recd = Recording(exchanges=[
        Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0", request=first, status=200, headers=[],
                 stream=False, body="{}"),
        Exchange(idx=1, path="/v1/chat/completions", provider="openai", key="k1", state_key="s1", request=healthy_next, status=200, headers=[],
                 stream=False, body="{}")])
    p = {"provider": "openai"}

    def run(next_messages, status=200, fault="length_cut"):
        reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": fault, "attempt": 1, "status": status},
                {**p, "idx": None, "how": "miss", "t": 1, "request": {"messages": next_messages}}]
        return classify(fault, 0, recd, reqs, 1, "", False, "ok")

    m = healthy_next["messages"]
    cut_plan = m[:2] + [{"role": "assistant", "content": "the compl"}, m[3]]
    r = run(cut_plan)                                                    # the healthy next request, with only the damaged reply different
    assert r.verdict == "SILENT" and "carried on exactly as in the healthy run" in r.detail and r.observed["next_move"] == "continued_healthy_flow"
    r = run(m[:2] + [{"role": "assistant", "content": "x"}, {"role": "tool", "tool_call_id": "c", "content": "done"}])
    assert r.verdict == "SILENT" and r.observed["next_move"] == "acted_on_reply"             # a tool result was built from the bad reply
    r = run(m[:2] + [{"role": "user", "content": "summarise the above and start again"}, {"role": "user", "content": "please"}, m[3]])
    assert r.verdict == "DIVERGED" and r.observed["next_move"] == "diverged" and "matches nothing recorded" in r.detail
    assert "5 messages (the failed request had 2)" in r.detail                               # facts, not a judgement
    assert r.verdict not in PROBLEM and r.verdict in REVIEW
    # no reply arrived (an error status): an agent that goes on with a request that matches nothing is still SILENT, as it always was
    assert run(m[:2] + [{"role": "user", "content": "The system did not respond. Answer anyway."}], status=500, fault="server_error").verdict == "SILENT"
    # every result carries its observations as data
    assert r.observed["attempts"] == 1 and r.observed["fault_status"] == 200


def test_a_cut_tool_call_the_framework_refused_is_a_review_but_one_it_may_have_run_is_not():
    """Found on pydantic-ai: after a cut tool call it validates the arguments, does not run the tool, and sends the model the validation
    error. A framework that completes the partial JSON and runs the tool (LangChain) must stay SILENT."""
    ask = {"input": [{"role": "user", "content": "where is order 42"}]}
    recd = Recording(exchanges=[Exchange(idx=0, path="/v1/responses", provider="openai", key="k0", state_key="s0", request=ask, status=200,
                                         headers=[], stream=True, events=[])])
    call = {"type": "function_call", "name": "get_order", "arguments": '{"order_', "call_id": "c1"}
    p = {"provider": "openai"}

    def verdict(*added, status=200):
        reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": "tool_args_cut", "attempt": 1, "status": status},
                {**p, "idx": None, "how": "miss", "t": 1, "request": {"input": ask["input"] + [call, *added]}}]
        return classify("tool_args_cut", 0, recd, reqs, 1, "", False, "ok")

    refused = {"type": "function_call_output", "call_id": "c1",
               "output": '{"error":[{"type":"json_invalid","msg":"Invalid JSON: EOF while parsing a string at line 1 column 8"}]}'}
    r = verdict(refused)
    assert r.verdict == "REPROMPTED" and "was rejected" in r.detail and "json_invalid" in r.detail
    assert verdict({"type": "function_call_output", "call_id": "c1", "output": "{'status': 'shipped'}"}).verdict == "SILENT"      # it ran
    assert verdict(refused, {"type": "function_call_output", "call_id": "c2", "output": "ok"}).verdict == "SILENT"           # one result is normal
    assert verdict().verdict == "SILENT"                                                                                      # no result at all
    assert verdict(refused, status=500).verdict == "SILENT"                                                                   # no reply arrived
    # the same refusal in chat-completions and Anthropic shapes
    chat_ask = {"messages": [{"role": "user", "content": "q"}]}
    chat_recd = Recording(exchanges=[Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0", request=chat_ask,
                                              status=200, headers=[], stream=True, events=[])])
    tc = {"role": "assistant", "content": None, "tool_calls": [{"id": "c1", "function": {"name": "get_order", "arguments": '{"order_'}}]}
    for result in ({"role": "tool", "tool_call_id": "c1", "content": "Error: Unterminated string starting at: line 1 column 2"},
                   {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "c1", "content": "Unexpected end of JSON input"}]}):
        reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": "tool_args_cut", "attempt": 1, "status": 200},
                {**p, "idx": None, "how": "miss", "t": 1, "request": {"messages": chat_ask["messages"] + [tc, result]}}]
        assert classify("tool_args_cut", 0, chat_recd, reqs, 1, "", False, "ok").verdict == "REPROMPTED"


def test_starting_over_that_never_succeeds_is_decided_by_how_it_ends():
    """Found on CrewAI: on a persistent error it retries the call, then restarts the whole task (its agent-level retry). That is not 'moved on'."""
    recd = Recording(exchanges=[_ex(0), _ex(1), _ex(2)])
    p = {"provider": "openai"}
    base = [{**p, "idx": 0, "how": "in_order", "t": 0}, {**p, "idx": 1, "how": "in_order", "t": 1, "fault": "server_error", "attempt": 1},
            {**p, "idx": 1, "how": "repeat", "t": 2, "attempt": 2, "fault": "server_error"}]
    restart = base + [{**p, "idx": 0, "how": "repeat", "t": 3}, {**p, "idx": 1, "how": "repeat", "t": 4, "attempt": 3, "fault": "server_error"}]
    r = classify("server_error", 1, recd, restart, 1, "", False, "ok")
    assert r.verdict == "SURFACED" and "after starting over from exchange 0" in r.detail
    assert not early_silent(1, restart[:4])                                  # the restart alone does not decide it
    storm = restart + [{**p, "idx": 0, "how": "repeat", "t": 5 + i} if i % 2 == 0 else {**p, "idx": 1, "how": "repeat", "t": 5 + i,
                       "fault": "server_error"} for i in range(10)]
    assert classify("server_error", 1, recd, storm, 1, "", False, "ok").verdict == "RETRY_STORM"
    # a different request, or one that matches nothing, still decides it at once
    assert early_silent(1, base[:2] + [{**p, "idx": 2, "how": "in_order", "t": 2}])
    assert early_silent(1, base[:2] + [{**p, "idx": None, "how": "miss", "t": 2}])


def test_a_context_length_error_answered_with_a_different_request_is_a_review():
    """Found on CrewAI: it sends a request asking the model to summarise the conversation, which is the right answer to the error."""
    asked = {"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "the whole long task"}]}
    recd = Recording(exchanges=[Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0", request=asked,
                                         status=200, headers=[], stream=False, body="{}")])
    p = {"provider": "openai"}

    def verdict(fault, request, status=400):
        reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": fault, "attempt": 1, "status": status},
                {**p, "idx": None, "how": "miss", "t": 1, "request": request}]
        return classify(fault, 0, recd, reqs, 1, "", False, "ok")

    summary = {"messages": [{"role": "system", "content": "You summarise agent conversations."},
                            {"role": "user", "content": "Create a structured summary that preserves what is needed to continue."}]}
    r = verdict("context_length", summary)
    assert r.verdict == "REPROMPTED" and "different request" in r.detail and "structured summary" in r.detail
    grown = {"messages": asked["messages"] + [{"role": "user", "content": "The request failed. Answer anyway."}]}
    assert verdict("context_length", grown).verdict == "SILENT"                  # only added to the failed conversation: made it bigger
    assert verdict("server_error", summary, status=500).verdict == "SILENT"      # the rule is for context-length errors only


def test_the_same_answer_with_a_framework_warning_before_it_is_still_recovered():
    from crosstrace.verdict import same_output
    assert same_output("answer", "answer") and same_output("", "") and same_output("[Warning] call failed\nanswer", "answer")
    assert not same_output("answer and more", "answer") and not same_output("something else", "answer") and not same_output("", "answer")
    recd = Recording(exchanges=[_ex(0)])
    p = {"provider": "openai"}
    reqs = [{**p, "idx": 0, "how": "in_order", "t": 0, "fault": "server_error", "attempt": 1},
            {**p, "idx": 0, "how": "repeat", "t": 1, "attempt": 2, "healed": "server_error"}]
    r = classify("server_error", 0, recd, reqs, 0, "[Warning] call failed\nanswer", False, "answer")
    assert r.verdict == "RECOVERED" and "extra output" in r.detail
    assert classify("server_error", 0, recd, reqs, 0, "a different answer", False, "answer").verdict == "RECOVERED_DIFFERENT"


def test_starting_over_is_a_recovery_but_a_changed_context_is_not():
    """An agent that recovers a failed model call by redoing its earlier steps is not SILENT: every request it sends is a recorded one."""
    recd = Recording(exchanges=[_ex(0), _ex(1), _ex(2)])
    p = {"provider": "openai"}
    seq = [{**p, "idx": 0, "how": "in_order", "t": 0}, {**p, "idx": 1, "how": "in_order", "t": 1},
           {**p, "idx": 2, "how": "in_order", "t": 2, "fault": "server_error", "attempt": 1}]
    restart = seq + [{**p, "idx": 0, "how": "repeat", "t": 3}, {**p, "idx": 1, "how": "repeat", "t": 4},
                     {**p, "idx": 2, "how": "repeat", "t": 5, "attempt": 2, "healed": "server_error"}]
    r = classify("server_error", 2, recd, restart, 0, "done", False, "done")
    assert r.verdict == "RECOVERED" and "after starting over from exchange 0" in r.detail
    assert classify("server_error", 2, recd, restart, 0, "different", False, "done").verdict == "RECOVERED_DIFFERENT"
    assert classify("server_error", 2, recd, restart, 1, "", False, "done").verdict == "SURFACED"
    # it starts over but never gets the failed call back: it moved on
    # it starts over but never gets the failed call back and exits 0: not 'moved on' (a framework's own retry looks like this), a review
    assert classify("server_error", 2, recd, seq + restart[3:5], 0, "done", False, "done").verdict == "ENDED_EARLY"
    # a request that matches nothing in the recording means its context changed: SILENT even if the failed call is retried later
    changed = seq + [{**p, "idx": None, "how": "miss", "t": 3}, {**p, "idx": 2, "how": "repeat", "t": 4, "attempt": 2}]
    assert classify("server_error", 2, recd, changed, 0, "done", False, "done").verdict == "SILENT"
    # a plain retry is still just a retry
    plain = seq + [{**p, "idx": 2, "how": "repeat", "t": 3, "attempt": 2}]
    r = classify("server_error", 2, recd, plain, 0, "done", False, "done")
    assert r.verdict == "RECOVERED" and "starting over" not in r.detail


def test_cut_non_streamed_answer_is_partial_when_printed_and_ended_early_when_not():
    """Found on a real non-streaming client: a length_cut answer printed as complete was reported as ENDED_EARLY because only streamed
    answers could be measured."""
    import json
    text = "Your order 42 ships on Friday and costs 12 euros."
    body = json.dumps({"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})
    ex = Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0", request={}, status=200,
                  headers=[], stream=False, body=body)
    recd = Recording(exchanges=[ex])
    sent = 22

    def reqs(fault):
        return [{"provider": "openai", "idx": 0, "how": "in_order", "t": 0, "fault": fault, "attempt": 1,
                 "fault_detail": {"chars_sent": sent, "chars_total": len(text)}}]

    r = classify("length_cut", 0, recd, reqs("length_cut"), 0, text[:sent], False, text)
    assert r.verdict == "PARTIAL" and f"{sent} of {len(text)}" in r.detail
    assert classify("length_cut", 0, recd, reqs("length_cut"), 0, "", False, text).verdict == "ENDED_EARLY"
    assert classify("length_cut", 0, recd, reqs("length_cut"), 0, text, False, text).verdict == "ENDED_EARLY"        # printed the whole answer anyway
    # chars_sent of a malformed body counts JSON characters, not answer text: never reported as a cut answer
    assert classify("malformed_body", 0, recd, reqs("malformed_body"), 0, text[:sent], False, text).verdict == "ENDED_EARLY"


def test_classify_unit_cases():
    recd = Recording(exchanges=[_ex(0), _ex(1)])
    base = {"provider": "openai"}
    reqs = [{**base, "idx": 0, "how": "in_order", "t": 0}, {**base, "idx": 1, "how": "in_order", "t": 1, "fault": "server_error",
                                                             "attempt": 1}]
    assert classify("server_error", 1, recd, reqs, 1, "", False, "ok").verdict == "SURFACED"
    assert classify("server_error", 1, recd, reqs, None, "", True, "ok").verdict == "HANG"
    # a miss before the faulted exchange: the trial says nothing about the agent
    bad = [{**base, "idx": None, "how": "miss", "t": 0}] + reqs[1:]
    assert classify("server_error", 1, recd, bad, 0, "", False, "ok").verdict == "REPLAY_UNSTABLE"
    # never reached exchange 1
    assert classify("server_error", 1, recd, reqs[:1], 0, "ok", False, "ok").verdict == "NOT_REACHED"
    # fallback to another model counts as a retry of the same exchange
    fb = reqs + [{**base, "idx": 1, "how": "fallback", "t": 2}]
    r = classify("server_error", 1, recd, fb, 0, "ok", False, "ok")
    assert r.verdict == "RECOVERED" and "fallback" in r.detail
    # the agent ran a tool on cut arguments: the detail names the tool and the arguments it used
    first = {"role": "user", "content": "where is order 42"}
    recd2 = Recording(exchanges=[Exchange(idx=0, path="/v1/chat/completions", provider="openai", key="k0", state_key="s0",
                                          request={"messages": [first]}, status=200, headers=[], stream=True, events=[])])
    nxt = {"messages": [first, {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "get_order", "arguments": '{"order_'}}]},
                        {"role": "tool", "tool_call_id": "c1", "content": "order not found"}]}
    reqs2 = [{**base, "idx": 0, "how": "in_order", "t": 0, "fault": "tool_args_cut", "attempt": 1},
             {**base, "idx": None, "how": "miss", "t": 1, "request": nxt}]
    r = classify("tool_args_cut", 0, recd2, reqs2, 0, "", False, "ok")
    assert r.verdict == "SILENT" and "carried tool call get_order {\"order_" in r.detail and "ran tool" not in r.detail
    assert "cannot show whether the tool's code ran" in r.detail
    assert early_silent(0, [{**base, "idx": 0, "fault": "x", "t": 0}, {**base, "idx": 1, "t": 1}])
    assert not early_silent(0, [{**base, "idx": 0, "fault": "x", "t": 0}, {**base, "idx": 0, "t": 1}, {**base, "idx": 1, "t": 2}])


# the tool results real frameworks sent back after a cut tool call (captured from replays on 2026-11-29)
@pytest.mark.parametrize("result", [
    "Error invoking tool 'get_order' with kwargs {} with error:\n order_id: Field required\n Please fix the error and try again.",
    "get_order() missing 1 required positional argument: 'order_id'",
    "track_shipment() missing 2 required positional arguments: 'carrier' and 'tracking_number'",
    "1 validation error for get_order\norder_id\n  Field required [type=missing]",
])
def test_an_argument_error_result_means_the_cut_call_was_rejected(result):
    from crosstrace.verdict import _REJECTION
    assert _REJECTION.search(result)


@pytest.mark.parametrize("result", [
    "order 4 not found", "no tracking information", "unknown tracking number",
    "{'customer': 'Asha', 'item': 'mug', 'status': 'shipped'}", "the refund requires a reason field", "validation passed",
])
def test_an_ordinary_tool_result_is_not_read_as_a_rejection(result):
    from crosstrace.verdict import _REJECTION
    assert not _REJECTION.search(result)

