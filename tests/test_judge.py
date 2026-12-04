from __future__ import annotations

import asyncio

import pytest

from branchy import BranchingChat
from branchy.router import RoutingJudge
from branchy.router.judge import SYSTEM_PROMPT

from conftest import Script


def fake(answer):
    """A complete() that records prompts and returns a fixed answer (or raises)."""
    calls = []

    def complete(messages):
        calls.append(messages)
        if isinstance(answer, Exception):
            raise answer
        return answer

    complete.calls = calls
    return complete


def test_firm_decisions_are_not_reviewed(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    d = script.router.route(script.tree, "Give me a vegan pasta sauce recipe")
    assert not d.tentative
    complete = fake("A")
    out = RoutingJudge(complete).review(script.tree, "x", d, script.router)
    assert out is d and not complete.calls


def test_override_to_new_topic(script: Script):
    script.say("who are you", "I'm an AI assistant. I can help with code and writing.")
    msg = "can we use fastapi in that"  # reference cue, weak evidence -> TENTATIVE
    d = script.router.route(script.tree, msg)
    assert d.tentative and d.target_message_id == script.A(1)
    out = RoutingJudge(fake("N")).review(script.tree, msg, d, script.router)
    assert out.target_message_id is None and out.action == "NEW"
    assert out.decided_by == "llm"
    assert out.llm.router_target == script.A(1) and not out.llm.agreed


def test_override_to_another_topic_sets_its_topic_id(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    script.say("who are you", "I'm an AI assistant. I can help with code and writing.")
    msg = "can we use fastapi in that"  # TENTATIVE, placed under "who are you"
    d = script.router.route(script.tree, msg)
    assert d.tentative and d.topic_id == script.U(2)
    judge = RoutingJudge(fake("A"))
    letters = "ABCDEFGHIJKLM"
    opts = judge.options(script.tree, d, script.router)
    letter = letters[opts.index(script.A(1))]  # the Postgres topic's latest reply
    out = RoutingJudge(fake(letter)).review(script.tree, msg, d, script.router)
    assert out.decided_by == "llm" and out.target_message_id == script.A(1)
    assert out.topic_id == script.U(1)


def test_options_most_recent_first_then_new(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    script.say("Give me a vegan pasta sauce recipe", "Tomato-basil with cashews.")
    d = script.router.route(script.tree, "how long does that take")
    judge = RoutingJudge(fake("A"))
    opts = judge.options(script.tree, d, script.router)
    assert opts[0] == script.A(2) and opts[-1] is None and script.A(1) in opts
    prompt = judge.prompt(script.tree, "how long does that take", opts)[1]["content"]
    assert "[A] (most recent exchange)" in prompt and "[N]" in prompt


def test_agreement_keeps_rules_decision(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    script.say("Give me a vegan pasta sauce recipe", "Tomato-basil with cashews.")
    msg = "how long does that take"
    d = script.router.route(script.tree, msg)
    assert d.tentative
    judge = RoutingJudge(fake("A"))
    letter = "ABCD"[judge.options(script.tree, d, script.router).index(d.target_message_id)]
    out = RoutingJudge(fake(letter)).review(script.tree, msg, d, script.router)
    assert out.target_message_id == d.target_message_id
    assert out.decided_by == "rules" and out.llm.agreed


def test_failures_keep_rules_decision(script: Script):
    script.say("who are you", "I'm an AI assistant.")
    msg = "can we use fastapi in that"
    d = script.router.route(script.tree, msg)
    for answer in (TimeoutError("slow"), "I am not sure", "Z"):
        out = RoutingJudge(fake(answer)).review(script.tree, msg, d, script.router)
        assert out.target_message_id == d.target_message_id
        assert out.decided_by == "rules" and out.llm.error


def test_kinds_filter(script: Script):
    script.say("who are you", "I'm an AI assistant.")
    msg = "can we use fastapi in that"
    d = script.router.route(script.tree, msg)
    assert d.uncertainty == "reference"
    complete = fake("N")
    out = RoutingJudge(complete, kinds=["band"]).review(script.tree, msg, d, script.router)
    assert out is d and not complete.calls


def test_chat_reviews_only_tentative_decisions(fake_llm):
    fake_llm.judge_answer = "N"
    chat = BranchingChat(model="openai/fake-model", store=None)
    chat.add_message("who are you")                 # empty tree: FIRM
    assert fake_llm.judge_calls == [] and chat.last_decision.llm is None
    chat.add_message("can we use fastapi in that")  # weak reference: TENTATIVE
    assert len(fake_llm.judge_calls) == 1
    assert chat.last_decision.action == "NEW" and chat.last_decision.decided_by == "llm"
    node = chat.tree.messages[chat.last_message_id]
    assert node.parent_message_id is None
    assert node.routing["llm"]["router_action"] == "CONTINUE"
    assert "llm overrode rules" in chat.describe()
    # the reply was written after routing, with the LLM's placement (no history)
    assert fake_llm.histories()[-1] == []


def test_chat_keeps_rules_when_review_fails(fake_llm):
    fake_llm.judge_answer = "no idea"
    chat = BranchingChat(model="openai/fake-model", store=None)
    chat.add_message("who are you")
    chat.add_message("can we use fastapi in that")
    d = chat.last_decision
    assert d.decided_by == "rules" and d.action == "CONTINUE" and d.llm.error


# ------------------------------------------------------------ prepare / conclude

def _tentative(script: Script):
    script.say("who are you", "I'm an AI assistant. I can help with code and writing.")
    msg = "can we use fastapi in that"  # reference cue, weak evidence -> TENTATIVE
    d = script.router.route(script.tree, msg)
    assert d.tentative
    return msg, d


def test_prepare_returns_none_for_firm_decisions(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    d = script.router.route(script.tree, "Give me a vegan pasta sauce recipe")
    assert RoutingJudge().prepare(script.tree, "x", d, script.router) is None


def test_prepare_conclude_matches_review(script: Script):
    msg, d = _tentative(script)
    judge = RoutingJudge(model_name="m")
    request = judge.prepare(script.tree, msg, d, script.router)
    assert request.error == "" and request.options[-1] is None
    assert request.messages[0]["content"] == SYSTEM_PROMPT
    out = judge.conclude(script.tree, d, script.router, request, answer="N",
                         latency_ms=7)
    old = RoutingJudge(fake("N"), model_name="m").review(script.tree, msg, d, script.router)
    assert out.model_dump(exclude={"llm"}) == old.model_dump(exclude={"llm"})
    assert out.llm.model_dump(exclude={"latency_ms"}) == old.llm.model_dump(exclude={"latency_ms"})
    assert out.llm.latency_ms == 7 and out.decided_by == "llm"


def test_timeout_is_stored_as_llm_error(script: Script, fake_llm):
    """The caller times the call; a timeout keeps the rules' placement."""
    from branchy.llm import LiteLLMClient, describe_error

    msg, d = _tentative(script)
    judge = RoutingJudge()
    request = judge.prepare(script.tree, msg, d, script.router)
    fake_llm.delay = 1.0
    client = LiteLLMClient("openai/fake-model")

    async def ask():
        return await asyncio.wait_for(client.acomplete(request.messages), 0.01)

    with pytest.raises(TimeoutError) as info:
        asyncio.run(ask())
    out = judge.conclude(script.tree, d, script.router, request,
                         error=describe_error(info.value, timeout=10.0))
    assert out.llm.error == "TimeoutError: timeout after 10.0 s"
    assert out.target_message_id == d.target_message_id and out.decided_by == "rules"


def test_error_inside_prepare_keeps_rules_placement(script: Script, monkeypatch):
    msg, d = _tentative(script)
    judge = RoutingJudge()

    def broken(*args):
        raise KeyError("gone")

    monkeypatch.setattr(judge, "options", broken)
    request = judge.prepare(script.tree, msg, d, script.router)
    assert request.error == "KeyError: 'gone'" and request.messages == []
    out = judge.conclude(script.tree, d, script.router, request, answer="N")
    assert out.target_message_id == d.target_message_id and out.decided_by == "rules"
    assert out.llm.error == "KeyError: 'gone'"


def test_from_litellm_async_pair(fake_llm):
    fake_llm.judge_answer = "N"
    judge, acomplete = RoutingJudge.from_litellm("openai/fake-model", async_=True)
    assert judge.complete is None and judge.model_name == "openai/fake-model"
    text = asyncio.run(acomplete([{"role": "system", "content": SYSTEM_PROMPT},
                                  {"role": "user", "content": "x"}]))
    assert text == "N" and len(fake_llm.judge_calls) == 1


def test_areply_sends_system_prompt_first(fake_llm):
    from branchy.llm import LiteLLMClient

    client = LiteLLMClient("openai/fake-model", system_prompt="be brief")
    history = [{"role": "user", "content": "hi"},
               {"role": "assistant", "content": "hello"},
               {"role": "user", "content": "how are you"}]
    assert asyncio.run(client.areply(history)) == "(stub) how are you"
    sent = fake_llm.reply_calls[-1]
    assert sent[0] == {"role": "system", "content": "be brief"} and sent[1:] == history
    assert fake_llm.histories()[-1] == history[:-1]
