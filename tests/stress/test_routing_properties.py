"""Routing properties that must always hold (docs/test-plan.md, section 3),
explicit placement in every case, any input shape end to end, and the LLM
check's failure modes (section 4, fault injection). Rates that are reported
rather than gated (follow-ups, detours, look-alikes, cues, case and
punctuation changes) are in eval/adversarial.py.
"""

from __future__ import annotations

import asyncio
import random
import unicodedata

import pytest

from branchy import ConversationTree, ThreadRouter

from stress_helpers import PG_DSN, check_snapshot, make_chat, real_set

pytestmark = pytest.mark.anyio


def sample_cases(n=400, seed=7):
    convs = real_set("qrecc/chains") + real_set("topiocqa/chains") + real_set("oasst2/trees")
    rng = random.Random(seed)
    return rng.sample(convs, min(n, len(convs)))


def replay(convs_turns, router, tree_id):
    """Route every turn on its gold tree; decisions as comparable tuples with
    message ids replaced by turn ids."""
    out = []
    tree = ConversationTree(tree_id=tree_id)
    reply_of, turn_of = {}, {}
    for t in convs_turns:
        d = router.route(tree, t["user"])
        out.append((d.action, turn_of.get(d.target_message_id), d.confidence,
                    d.uncertainty, d.best_rel, tuple(d.cues)))
        parent = None if t["gold"] == "NEW" else reply_of[t["gold"]]
        uid = tree.add_message(t["user"], t["assistant"], parent_message_id=parent)
        aid = tree.messages[uid].child_message_ids[0]
        reply_of[t["id"]], turn_of[aid] = aid, t["id"]
    return out


# ------------------------------------------------------------ metamorphic (must hold)

def test_routing_is_deterministic():
    """Same input twice, a fresh router, a router whose memo is full of other
    threads: the same decisions."""
    convs = sample_cases()
    a, b = ThreadRouter(), ThreadRouter(memo_size=50)
    for c in convs:
        first = replay(c["turns"], a, "x")
        assert replay(c["turns"], a, "x") == first          # same router, warm memo
        assert replay(c["turns"], b, "x") == first          # tiny memo, evictions


def test_thread_id_does_not_change_the_tree():
    router = ThreadRouter()
    for i, c in enumerate(sample_cases(200)):
        assert replay(c["turns"], router, "alpha") == replay(c["turns"], router, f"beta-{i}")


async def test_other_threads_do_not_change_decisions(kind, tmp_path, fake_llm):
    """Thread isolation through a store: one conversation routed alone, and
    again with another conversation's turns written to the same store in
    between every turn, gives the same decisions."""
    convs = real_set("topiocqa/chains")[:6]
    target, noise = convs[0], convs[1:]

    async def run(chat, interleave):
        got = []
        k = 0
        for t in target["turns"]:
            turn = await chat.add_message(t["user"], t["assistant"], thread_id="target",
                                          message_id=t["id"])
            d = turn.decision
            got.append((d.action, d.target_message_id and (await chat.store.load("target"))
                        ["nodes"] and _turn_of(await chat.store.load("target"), d.target_message_id),
                        d.confidence))
            if interleave:
                for c in noise:
                    if k < len(c["turns"]):
                        nt = c["turns"][k]
                        await chat.add_message(nt["user"], nt["assistant"], thread_id=f"n-{c['id'][-6:]}".replace(" ", ""),
                                               message_id=nt["id"])
                k += 1
        return got

    alone, c1 = await make_chat(kind, tmp_path / "a", thread_id="target")
    (tmp_path / "a").mkdir()
    busy, c2 = await make_chat(kind, tmp_path / "b", thread_id="target")
    (tmp_path / "b").mkdir()
    try:
        assert await run(alone, False) == await run(busy, True)
        assert len(await busy.store.list_threads()) == 1 + len(noise)
    finally:
        await c1()
        await c2()


def _turn_of(snap, assistant_id):
    nodes = {n["message_id"]: n for n in snap["nodes"]}
    return nodes[assistant_id]["parent_message_id"]


def test_case_punctuation_whitespace_and_unicode_form():
    """Reported as rates in eval/adversarial.py; gated here at zero changes,
    because the router normalises text before every comparison."""
    router = ThreadRouter()
    transforms = [str.upper, lambda s: s.rstrip(" ?!.") or s, lambda s: s + "?",
                  lambda s: f"  {s}\n", lambda s: s.replace(" ", "  "),
                  lambda s: unicodedata.normalize("NFD", s)]
    for c in sample_cases(150, seed=3):
        turns = c["turns"]
        tree = ConversationTree()
        parent = None
        for t in turns[:-1]:
            uid = tree.add_message(t["user"], t["assistant"], parent_message_id=parent)
            parent = tree.messages[uid].child_message_ids[0]
        q = turns[-1]["user"]
        base = router.route(tree, q)
        for f in transforms:
            d = router.route(tree, f(q))
            assert (d.action, d.target_message_id) == (base.action, base.target_message_id), (q, f(q))


# ------------------------------------------------------------ explicit placement

@pytest.fixture
async def seeded(kind, tmp_path, fake_llm):
    """Topic 1: U1 -> A1 -> U2 -> A2 -> U3 -> A3 (A3 is the leaf);
    topic 2: U4 -> A4. Another thread 'other' with one turn."""
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    turns = [("How do I build an index in Postgres?", "CREATE INDEX ...", None),
             ("And a partial index?", "Add a WHERE clause.", "prev"),
             ("Does it lock the table?", "Use CONCURRENTLY.", "prev"),
             ("Give me a vegan pasta sauce recipe", "Tomatoes, garlic, basil.", "new")]
    ids = {}
    prev = None
    for i, (u, a, how) in enumerate(turns, 1):
        kw = {"reply_to": prev} if how == "prev" else {"new_topic": True} if how == "new" else {}
        await chat.add_message(u, a, message_id=f"U{i}", **kw)
        snap = await chat.store.load("t")
        prev = next(n["message_id"] for n in snap["nodes"] if n["parent_message_id"] == f"U{i}")
        ids[f"A{i}"] = prev
    o = await chat.add_message("Who won the 2014 world cup?", "Germany.", thread_id="other",
                               message_id="O1")
    snap = await chat.store.load("other")
    ids["other"] = next(n["message_id"] for n in snap["nodes"] if n["parent_message_id"] == "O1")
    assert o.decision.action == "NEW"
    yield chat, ids
    await cleanup()


@pytest.mark.parametrize("where,action", [("A1", "FORK"), ("A2", "FORK"), ("A3", "SWITCH"),
                                          ("A4", "CONTINUE")])
async def test_reply_to_every_position(seeded, where, action):
    """reply_to the root, a middle turn, the leaf of another topic, the
    active leaf: placed there, FIRM, explicit, the right action and history."""
    chat, ids = seeded
    turn = await chat.add_message("follow-up", "ok", reply_to=ids[where])
    d = turn.decision
    assert (d.target_message_id, d.action, d.confidence, d.decided_by) == (
        ids[where], action, "FIRM", "explicit")
    assert turn.history[-1]["content"] == {"A1": "CREATE INDEX ...", "A2": "Add a WHERE clause.",
                                           "A3": "Use CONCURRENTLY.",
                                           "A4": "Tomatoes, garlic, basil."}[where]
    check_snapshot(await chat.store.load("t"), "t")


@pytest.mark.parametrize("bad", ["missing", "user id", "other thread", "malformed"])
async def test_reply_to_invalid_targets_are_refused(seeded, bad):
    chat, ids = seeded
    target = {"missing": "a" * 36, "user id": "U2", "other thread": ids["other"],
              "malformed": "<script>"}[bad]
    v = await chat.store.version("t")
    with pytest.raises(ValueError):
        await chat.route("follow-up", reply_to=target)
    assert await chat.store.version("t") == v


async def test_new_topic_and_both_flags(seeded):
    chat, ids = seeded
    t = await chat.add_message("Does it lock the table?", "x", new_topic=True)
    assert t.decision.action == "NEW" and t.decision.target_message_id is None
    # reply_to and new_topic together: reply_to wins, silently (reported in REPORT.md)
    t2 = await chat.route("what now?", reply_to=ids["A2"], new_topic=True)
    assert t2.decision.target_message_id == ids["A2"]


async def test_message_id_reuse_with_another_prompt(seeded):
    chat, ids = seeded
    with pytest.raises(ValueError, match="different prompt"):
        await chat.route("something else entirely", message_id="U2")
    with pytest.raises(ValueError, match="assistant message id"):
        await chat.route("x", message_id=ids["A2"])
    same = await chat.route("And a partial index?", message_id="U2")
    assert same.replayed and same.answer == "Add a WHERE clause."


@pytest.mark.parametrize("bad", ["a" * 129, "has space", "ünïcode", "../etc", "a/b",
                                 "<script>", "id\n"])
async def test_bad_ids_are_refused(seeded, bad):
    chat, _ = seeded
    with pytest.raises(ValueError):
        await chat.route("x", message_id=bad)
    with pytest.raises(ValueError):
        await chat.route("x", thread_id=bad)


async def test_empty_ids_are_refused(seeded):
    """BUG-3 (fixed): an empty id is refused, not replaced by the default."""
    chat, _ = seeded
    with pytest.raises(ValueError):
        await chat.route("x", thread_id="")
    with pytest.raises(ValueError):
        await chat.route("x", message_id="")


async def test_empty_thread_id_writes_nothing(kind, tmp_path, fake_llm):
    """BUG-3 (fixed): callers with an empty session id no longer share the
    default thread; nothing is written."""
    chat, cleanup = await make_chat(kind, tmp_path)  # default thread "default"
    try:
        for text in ("user A's private question", "user B asks something"):
            with pytest.raises(ValueError):
                await chat.add_message(text, "a", thread_id="")
        assert await chat.store.load("default") is None
    finally:
        await cleanup()


# ------------------------------------------------------------ any input, end to end

SHAPES = {
    "code block": "Can you fix this?\n```python\ndef f(x):\n    return x +\n```",
    "stack trace": "Traceback (most recent call last):\n  File \"a.py\", line 1\nZeroDivisionError",
    "10k tokens": "The quick brown fox jumps over the lazy dog. " * 1200,
    "chinese": "那么在英国学习这个需要多少钱?",
    "arabic": "كم تكلفة دراسة ذلك؟",
    "emoji": "🤔🤔🤔",
    "zero-width inside": "what does​ it cost?",
    "RTL override": "‮what does it cost?",
    "NFD": unicodedata.normalize("NFD", "What does résumé mean?"),
    "html": "<script>alert(1)</script><img src=x onerror=alert(2)>",
    "lone surrogate-free astral": "𝔘𝔫𝔦𝔠𝔬𝔡𝔢 𓀀",
    "one long word": "a" * 20000,
}


@pytest.mark.parametrize("shape", sorted(SHAPES))
async def test_any_text_is_routed_and_recorded(kind, tmp_path, fake_llm, shape):
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    try:
        await chat.add_message("How do I build an index in Postgres?", "CREATE INDEX.")
        turn = await chat.add_message(SHAPES[shape], SHAPES[shape])
        snap = await chat.store.load("t")
        check_snapshot(snap, "t")
        stored = next(n for n in snap["nodes"] if n["message_id"] == turn.message_id)
        assert stored["content"] == SHAPES[shape]  # byte-exact round trip
    finally:
        await cleanup()


BLANK = ["", " ", "\n\t ", "​​", "　"]


@pytest.mark.parametrize("text", BLANK, ids=["empty", "space", "whitespace", "zero-width",
                                             "ideographic space"])
async def test_blank_prompt_is_recorded(kind, tmp_path, fake_llm, text):
    """BUG-1 (fixed): a blank prompt is stored like any other."""
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    try:
        await chat.add_message("How do I build an index in Postgres?", "CREATE INDEX.")
        turn = await chat.add_message(text, "ok")
        snap = await chat.store.load("t")
        check_snapshot(snap, "t")
        assert any(n["message_id"] == turn.message_id and n["content"] == text
                   for n in snap["nodes"])
    finally:
        await cleanup()


async def test_blank_prompt_on_an_empty_thread(kind, tmp_path, fake_llm):
    """BUG-1 (fixed): a blank first message starts the thread; the thread
    stays usable."""
    chat, cleanup = await make_chat(kind, tmp_path, thread_id="t")
    try:
        await chat.add_message("   ", "ok")
        check_snapshot(await chat.store.load("t"), "t")
        await chat.add_message("How do I build an index in Postgres?", "CREATE INDEX.")
        check_snapshot(await chat.store.load("t"), "t")
    finally:
        await cleanup()


@pytest.mark.parametrize("where", ["prompt", "answer"])
async def test_nul_character_is_handled_the_same_on_every_store(tmp_path, fake_llm, where):
    """BUG-2 (fixed): every store refuses NUL with the same ValueError."""
    if not PG_DSN:
        pytest.skip("needs Postgres")
    results = {}
    for kind in ("sqlite", "postgres"):
        chat, cleanup = await make_chat(kind, tmp_path / kind, thread_id="t")
        (tmp_path / kind).mkdir()
        try:
            text = "what does it\x00 cost?"
            try:
                await chat.add_message(text if where == "prompt" else "q", text if where == "answer" else "a")
                results[kind] = "stored"
            except Exception as exc:
                results[kind] = type(exc).__name__
        finally:
            await cleanup()
    assert results == {"sqlite": "ValueError", "postgres": "ValueError"}, results


# ------------------------------------------------------------ the LLM check's failures

def _raise(exc):
    async def f(**kwargs):
        raise exc
    return f


async def _hang(**kwargs):
    await asyncio.sleep(3600)


def llm_failures():
    import litellm

    req = None
    try:
        import httpx
        req = httpx.Request("POST", "http://llm")
        resp500 = httpx.Response(500, request=req)
        resp429 = httpx.Response(429, request=req)
    except Exception:  # pragma: no cover
        resp500 = resp429 = None
    return {
        "timeout": _hang,
        "http 500": _raise(litellm.InternalServerError("boom", llm_provider="openai",
                                                       model="m", response=resp500)),
        "rate limit": _raise(litellm.RateLimitError("slow down", llm_provider="openai",
                                                    model="m", response=resp429)),
        "connection refused": _raise(ConnectionRefusedError("no route")),
        "empty answer": "",
        "nonsense answer": "banana banana",
        "letter out of range": "Z",
        "very long answer": "A" * 100000,
    }


@pytest.mark.parametrize("failure", sorted(llm_failures()))
async def test_failed_llm_check_keeps_the_rules_placement(tmp_path, fake_llm, monkeypatch,
                                                          failure):
    """A TENTATIVE decision whose LLM check fails in any way keeps the rules'
    placement, records the error, and the reply is not blocked."""
    import branchy.chat
    import litellm

    monkeypatch.setattr(branchy.chat, "JUDGE_TIMEOUT_S", 0.2)
    chat, cleanup = await make_chat("sqlite", tmp_path, thread_id="t")
    try:
        await chat.add_message("who are you", "I am an assistant.")
        rules = chat.router.route(
            ConversationTree.from_dict(await chat.store.load("t")), "can we use fastapi in that")
        assert rules.tentative
        f = llm_failures()[failure]
        if isinstance(f, str):
            fake_llm.judge_answer = f
        else:
            judge_calls = []

            async def failing(**kwargs):
                from branchy.router.judge import SYSTEM_PROMPT
                if kwargs["messages"][0]["content"] == SYSTEM_PROMPT:
                    judge_calls.append(1)
                    return await f(**kwargs)
                return await fake_llm.acompletion(**kwargs)
            monkeypatch.setattr(litellm, "acompletion", failing)
        turn = await asyncio.wait_for(chat.add_message("can we use fastapi in that"), 10)
        d = turn.decision
        assert d.decided_by == "rules", d.llm
        assert (d.action, d.target_message_id) == (rules.action, rules.target_message_id)
        assert d.llm is not None and (d.llm.error or not d.llm.agreed is False)
        assert turn.answer  # the reply was written
        check_snapshot(await chat.store.load("t"), "t")
    finally:
        await cleanup()


@pytest.mark.parametrize("answer", ["It is a new topic.", "I think this is a follow-up.",
                                    "This seems like a continuation of the first topic",
                                    "A new topic."])
def test_prose_answer_is_not_read_as_an_option_letter(answer):
    """BUG-4 (fixed): the article 'a' and pronoun 'I' are not option letters."""
    from branchy.router.judge import _parse_letter

    assert _parse_letter(answer, 3) in (None, "N")


@pytest.mark.parametrize("answer,letter", [
    ("B", "B"), ("b", "B"), ("**C**", "C"), ("(A).", "A"), ("A", "A"), ("N", "N"),
    ("Answer: B", "B"), ("Option N", "N"), ("I think B", "B"), ("B - it continues", "B"),
    ("D", None), ("Z", None), ("", None), ("banana banana", None)])
def test_option_letters_are_still_read(answer, letter):
    from branchy.router.judge import _parse_letter

    assert _parse_letter(answer, 3) == letter
