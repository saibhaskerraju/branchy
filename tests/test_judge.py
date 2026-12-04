from __future__ import annotations

import asyncio

import pytest

from branchy import BranchingChat
from branchy.router import RoutingJudge
from branchy.router.judge import SYSTEM_PROMPT

from conftest import Script


def review(answer, tree, message, decision, router, **judge_kwargs):
    """prepare + a fixed answer (or an exception from the call) + conclude,
    as BranchingChat.route() does. Returns the decision unchanged (the same
    object) when no check is needed."""
    from branchy.llm import describe_error

    judge = RoutingJudge(**judge_kwargs)
    request = judge.prepare(tree, message, decision, router)
    if request is None:
        return decision
    if isinstance(answer, Exception):
        return judge.conclude(tree, decision, router, request,
                              error=describe_error(answer))
    return judge.conclude(tree, decision, router, request, answer=answer)


def test_firm_decisions_are_not_reviewed(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    d = script.router.route(script.tree, "Give me a vegan pasta sauce recipe")
    assert not d.tentative
    out = review("A", script.tree, "x", d, script.router)
    assert out is d


def test_override_to_new_topic(script: Script):
    script.say("who are you", "I'm an AI assistant. I can help with code and writing.")
    msg = "can we use fastapi in that"  # reference cue, weak evidence -> TENTATIVE
    d = script.router.route(script.tree, msg)
    assert d.tentative and d.target_message_id == script.A(1)
    out = review("N", script.tree, msg, d, script.router)
    assert out.target_message_id is None and out.action == "NEW"
    assert out.decided_by == "llm"
    assert out.llm.router_target == script.A(1) and not out.llm.agreed


def test_override_to_another_topic_sets_its_topic_id(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    script.say("who are you", "I'm an AI assistant. I can help with code and writing.")
    msg = "can we use fastapi in that"  # TENTATIVE, placed under "who are you"
    d = script.router.route(script.tree, msg)
    assert d.tentative and d.topic_id == script.U(2)
    judge = RoutingJudge()
    letters = "ABCDEFGHIJKLM"
    opts = judge.options(script.tree, d, script.router)
    letter = letters[opts.index(script.A(1))]  # the Postgres topic's latest reply
    out = review(letter, script.tree, msg, d, script.router)
    assert out.decided_by == "llm" and out.target_message_id == script.A(1)
    assert out.topic_id == script.U(1)


def test_options_most_recent_first_then_new(script: Script):
    script.say("How do I build an index in Postgres?", "Use CREATE INDEX.")
    script.say("Give me a vegan pasta sauce recipe", "Tomato-basil with cashews.")
    d = script.router.route(script.tree, "how long does that take")
    judge = RoutingJudge()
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
    judge = RoutingJudge()
    letter = "ABCD"[judge.options(script.tree, d, script.router).index(d.target_message_id)]
    out = review(letter, script.tree, msg, d, script.router)
    assert out.target_message_id == d.target_message_id
    assert out.decided_by == "rules" and out.llm.agreed


def test_failures_keep_rules_decision(script: Script):
    script.say("who are you", "I'm an AI assistant.")
    msg = "can we use fastapi in that"
    d = script.router.route(script.tree, msg)
    for answer in (TimeoutError("slow"), "I am not sure", "Z"):
        out = review(answer, script.tree, msg, d, script.router)
        assert out.target_message_id == d.target_message_id
        assert out.decided_by == "rules" and out.llm.error


def test_kinds_filter(script: Script):
    script.say("who are you", "I'm an AI assistant.")
    msg = "can we use fastapi in that"
    d = script.router.route(script.tree, msg)
    assert d.uncertainty == "reference"
    out = review("N", script.tree, msg, d, script.router, kinds=["band"])
    assert out is d


@pytest.mark.anyio
async def test_chat_reviews_only_tentative_decisions(fake_llm):
    fake_llm.judge_answer = "N"
    async with BranchingChat(model="openai/fake-model", store=None) as chat:
        first = await chat.add_message("who are you")  # empty thread: FIRM
        assert fake_llm.judge_calls == [] and first.decision.llm is None
        turn = await chat.add_message("can we use fastapi in that")  # TENTATIVE
        assert len(fake_llm.judge_calls) == 1
        assert turn.decision.action == "NEW" and turn.decision.decided_by == "llm"
        snap = await chat.store.load("default")
        node = next(n for n in snap["nodes"] if n["message_id"] == turn.message_id)
        assert node["parent_message_id"] is None
        assert node["routing"]["llm"]["router_action"] == "CONTINUE"
        assert "llm overrode rules" in await chat.describe(turn)
    # the reply was written after routing, with the LLM's placement (no history)
    assert fake_llm.histories()[-1] == []


@pytest.mark.anyio
async def test_chat_keeps_rules_when_review_fails(fake_llm):
    fake_llm.judge_answer = "no idea"
    async with BranchingChat(model="openai/fake-model", store=None) as chat:
        await chat.add_message("who are you")
        d = (await chat.add_message("can we use fastapi in that")).decision
    assert d.decided_by == "rules" and d.action == "CONTINUE" and d.llm.error


@pytest.mark.anyio
async def test_chat_check_timeout_keeps_rules(fake_llm, monkeypatch):
    import branchy.chat

    monkeypatch.setattr(branchy.chat, "JUDGE_TIMEOUT_S", 0.01)
    fake_llm.judge_answer = "N"
    async with BranchingChat(model="openai/fake-model", store=None) as chat:
        await chat.add_message("who are you")
        fake_llm.delay = 1.0
        turn = await chat.route("can we use fastapi in that")
    d = turn.decision
    assert d.decided_by == "rules" and d.llm.error == "TimeoutError: timeout after 0.01 s"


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


def test_prepare_conclude_applies_the_answer(script: Script):
    msg, d = _tentative(script)
    judge = RoutingJudge(model_name="m")
    request = judge.prepare(script.tree, msg, d, script.router)
    assert request.error == "" and request.options[-1] is None
    assert request.messages[0]["content"] == SYSTEM_PROMPT
    out = judge.conclude(script.tree, d, script.router, request, answer="N",
                         latency_ms=7)
    assert out.llm.latency_ms == 7 and out.decided_by == "llm"
    assert out.llm.model == "m" and out.llm.choice == "N" and not out.llm.agreed
    assert out.target_message_id is None and out.llm.options == request.options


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
    judge, acomplete = RoutingJudge.from_litellm("openai/fake-model")
    assert judge.model_name == "openai/fake-model"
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
