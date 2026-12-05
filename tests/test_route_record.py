"""route() and record() through BranchingChat, on SQLite and Postgres (design 0005, §7)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from branchy import BranchingChat, StoreConflict, Turn

MODEL = "openai/fake-model"
PG = ("How do I build an index in Postgres?", "Use CREATE INDEX on the column.")
FOLLOW = "And a partial index?"

from conftest import PG_DSN, STORE_KINDS, open_test_chat  # noqa: E402

pytestmark = pytest.mark.anyio


@pytest.fixture(params=STORE_KINDS)
def kind(request):
    return request.param


@pytest.fixture
async def chat(kind, fake_llm):
    c, cleanup = await open_test_chat(kind, model=MODEL, thread_id="t")
    yield c
    await cleanup()


@pytest.fixture
def store(chat):
    return chat.store


async def stored_ids(store, thread="t"):
    snap = await store.load(thread)
    return [] if snap is None else [n["message_id"] for n in snap["nodes"]]


# ------------------------------------------------------------ route

async def test_route_writes_nothing(chat, store):
    turn = await chat.route(PG[0], message_id="u1")
    assert await store.load("t") is None
    assert turn.answer is None and not turn.replayed and turn.base_version == 0


async def test_history_and_messages(chat):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    assert turn.history == [{"role": "user", "content": PG[0]},
                            {"role": "assistant", "content": PG[1]}]
    assert turn.messages == [*turn.history, {"role": "user", "content": FOLLOW}]
    assert all(m["role"] != "system" for m in turn.messages)


async def test_record_keeps_decided_by(chat):
    await chat.add_message(*PG, message_id="u1")
    a1 = await chat.message_id("A1")
    turn = await chat.route(FOLLOW, message_id="u2", reply_to=a1)
    saved = await chat.record(turn, "Add a WHERE clause.")
    assert saved.decision.decided_by == "explicit" and saved.answer == "Add a WHERE clause."
    assert saved.decision.saved_version == 2 and not saved.decision.stale


async def test_replay(chat, store):
    await chat.add_message(*PG, message_id="u1")
    first = await chat.add_message(FOLLOW, "Add a WHERE clause.", message_id="u2")
    again = await chat.route(FOLLOW, message_id="u2")
    assert again.replayed and again.answer == "Add a WHERE clause."
    assert again.history == first.history
    assert again.decision.target_message_id == first.decision.target_message_id
    again2 = await chat.add_message(FOLLOW, "other", message_id="u2")
    assert again2.replayed and again2.answer == "Add a WHERE clause."
    assert len(await stored_ids(store)) == 4


async def test_duplicate_record_returns_stored_answer(chat, store, caplog):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    await chat.record(turn, "first answer")
    with caplog.at_level(logging.INFO, logger="branchy"):
        again = await chat.record(turn, "second answer")
    assert again.answer == "first answer"
    dup = [r for r in caplog.records if r.getMessage() == "record.duplicate"]
    assert dup and dup[0].answer_matches is False
    assert len(await stored_ids(store)) == 4


async def test_conflict_re_applies(chat, store, caplog):
    await chat.add_message(*PG, message_id="u1")
    late = await chat.route(FOLLOW, message_id="late")
    assert late.decision.action == "CONTINUE"
    # another turn continues A1 first
    await chat.add_message("What about a covering index?", "Use INCLUDE.",
                           message_id="other")
    with caplog.at_level(logging.INFO, logger="branchy"):
        saved = await chat.record(late, "Add a WHERE clause.")
    d = saved.decision
    assert d.stale and d.action == "FORK" and d.reclassified_from == "CONTINUE"
    assert d.target_message_id == late.decision.target_message_id
    assert d.base_version == 1 and d.saved_version == 3
    stale = [r for r in caplog.records if r.getMessage() == "record.stale"]
    assert stale and stale[0].reclassified_from == "CONTINUE"
    assert "stale: yes (base v1, saved v3)" in await chat.explain(saved)
    assert "reclassified from: CONTINUE" in await chat.explain(saved)


async def test_five_conflicts_raise_and_store_nothing(chat, store, monkeypatch, caplog):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    before = await stored_ids(store)
    calls = []

    async def conflict(*args, **kwargs):
        calls.append(1)
        raise StoreConflict("simulated")

    monkeypatch.setattr(store, "save_turn", conflict)
    with caplog.at_level(logging.INFO, logger="branchy"), \
            pytest.raises(StoreConflict) as info:
        await chat.record(turn, "x")
    assert str(info.value) == ("turn u2 not saved after 5 conflicts; calling "
                               "record() again with the same Turn is safe")
    assert len(calls) == 5
    retries = [r for r in caplog.records if r.getMessage() == "record.conflict_retry"]
    assert [r.attempt for r in retries] == [1, 2, 3, 4, 5]
    gave_up = [r for r in caplog.records if r.getMessage() == "record.gave_up"]
    assert gave_up and gave_up[0].attempts == 5
    monkeypatch.undo()
    assert await stored_ids(store) == before == ["u1", before[1]]


async def test_store_error_propagates_and_retry_stores_once(chat, store, monkeypatch):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    real = store.save_turn

    async def broken(*args, **kwargs):
        raise OSError("disk unplugged")

    monkeypatch.setattr(store, "save_turn", broken)
    with pytest.raises(OSError):
        await chat.record(turn, "x")
    monkeypatch.setattr(store, "save_turn", real)
    await chat.record(turn, "x")
    await chat.record(turn, "x")
    assert (await stored_ids(store)).count("u2") == 1


async def test_turn_round_trips_and_is_recorded_by_another_object(chat, store, kind,
                                                                  fake_llm):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    data = turn.model_dump(mode="json")
    url = PG_DSN if kind == "postgres" else None  # same database, another object
    async with BranchingChat(model=MODEL, postgres_url=url, thread_id="t") as other:
        saved = await other.record(Turn.model_validate(data), "Add a WHERE clause.")
    assert saved.answer == "Add a WHERE clause." and "u2" in await stored_ids(store)


async def test_add_message_returns_the_answer(chat, fake_llm):
    fake_llm.replies = {PG[0]: PG[1]}
    turn = await chat.add_message(PG[0])
    assert turn.answer == PG[1]
    assert fake_llm.reply_calls[-1][1:] == turn.messages


async def test_two_threads_stay_separate(chat, store):
    await chat.add_message(*PG, thread_id="a")
    turn = await chat.add_message(FOLLOW, "x", thread_id="b")
    assert turn.decision.action == "NEW" and turn.history == []
    assert await store.list_threads() == ["a", "b"]


async def test_slow_check_does_not_block_others(chat, fake_llm):
    await chat.add_message("who are you", "I'm an AI assistant.", thread_id="slow")
    fake_llm.judge_answer = "N"
    fake_llm.delay = 0.3
    order = []

    async def slow():
        await chat.route("can we use fastapi in that", thread_id="slow")
        order.append("slow")

    async def fast():
        await asyncio.sleep(0.05)
        await chat.route(PG[0], thread_id="fast")  # FIRM on an empty thread
        order.append("fast")

    await asyncio.gather(slow(), fast())
    assert order == ["fast", "slow"] and len(fake_llm.judge_calls) == 1


async def test_cancellation_during_check_stores_nothing(chat, store, fake_llm):
    await chat.add_message("who are you", "I'm an AI assistant.", message_id="u1")
    before = (await store.version("t"), await stored_ids(store))
    fake_llm.delay = 5
    task = asyncio.create_task(
        chat.add_message("can we use fastapi in that", message_id="u2"))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fake_llm.judge_calls) == 1  # cancelled inside the check
    assert (await store.version("t"), await stored_ids(store)) == before


async def test_bad_turn_target_raises(chat):
    await chat.add_message(*PG, message_id="u1")
    turn = await chat.route(FOLLOW, message_id="u2")
    bad = turn.model_copy(update={"decision": turn.decision.model_copy(
        update={"target_message_id": "u1"})})
    with pytest.raises(ValueError, match="not an assistant"):
        await chat.record(bad, "x")
