"""core.py: route and record plans on snapshots, with no store (design 0005)."""

from __future__ import annotations

import pytest

from branchy import ConversationTree
from branchy.core import finish_route, plan_record, plan_route
from branchy.router.judge import RoutingJudge
from branchy.turn import Turn, check_id

T = "t1"
PG = ("How do I build an index in Postgres?", "Use CREATE INDEX on the column.")
PASTA = ("Give me a vegan pasta sauce recipe", "Tomato-basil with cashews.")


def route(router, snap, prompt, message_id, **kw) -> Turn:
    plan = plan_route(snap, T, prompt, message_id=message_id, router=router, **kw)
    return finish_route(plan, router=router)


def record(router, snap, turn, answer):
    """(snapshot after the save, the plan)."""
    plan = plan_record(snap, turn, answer, router=router)
    if plan.duplicate is not None:
        return snap, plan
    tree = ConversationTree.from_dict(snap) if snap else ConversationTree(tree_id=T)
    for n in plan.nodes:  # what a store's save_turn does
        from branchy.models import MessageNode

        node = MessageNode(**n)
        tree.messages[node.message_id] = node
        if node.parent_message_id in tree.messages:
            parent = tree.messages[node.parent_message_id]
            if node.message_id not in parent.child_message_ids:
                parent.child_message_ids.append(node.message_id)
    tree.seq = plan.tree_meta["seq"]
    tree.active_root_id = plan.tree_meta["active_root_id"]
    tree.version = plan.expected_version + 1
    return tree.to_dict(), plan


def turns(router, *pairs, snap=None, prefix="u"):
    """Route and record each (prompt, answer) with ids <prefix>1, <prefix>2,
    ...; the snapshot after the last save."""
    for i, (prompt, answer) in enumerate(pairs, 1):
        turn = route(router, snap, prompt, f"{prefix}{i}")
        snap, _ = record(router, snap, turn, answer)
    return snap


def assistant_of(snap, user_id):
    return next(n["message_id"] for n in snap["nodes"]
                if n["parent_message_id"] == user_id and n["node_type"] == "assistant")


# ------------------------------------------------------------ ids

@pytest.mark.parametrize("bad", ["", "a b", "x" * 129, "<script>", "é", "a/b"])
def test_bad_ids_raise(router, bad):
    with pytest.raises(ValueError):
        check_id(bad)
    with pytest.raises(ValueError):
        plan_route(None, T, "hi", message_id=bad, router=router)
    with pytest.raises(ValueError):
        plan_route(None, bad, "hi", message_id="m1", router=router)


def test_sdk_style_ids_are_accepted(router):
    for ok in ["run-123:step-4", "0b9e8c1e-6a8f-4f0e-9d65-1c2a5f0f7e11", "a.b_c"]:
        assert check_id(ok) == ok


# ------------------------------------------------------------ tree

def test_add_message_with_existing_id_raises_and_keeps_seq():
    tree = ConversationTree(tree_id=T)
    tree.add_message("hi", "hello", user_message_id="u1")
    seq, version = tree.seq, tree.version
    with pytest.raises(ValueError):
        tree.add_message("again", "x", user_message_id="u1")
    assert (tree.seq, tree.version, len(tree.messages)) == (seq, version, 2)
    assert tree.to_dict()["thread_id"] == T


# ------------------------------------------------------------ route

def test_route_on_empty_thread(router):
    turn = route(router, None, PG[0], "u1")
    assert turn.decision.action == "NEW" and turn.base_version == 0
    assert turn.history == [] and turn.answer is None and not turn.replayed
    assert turn.messages == [{"role": "user", "content": PG[0]}]


def test_turn_round_trips_through_json(router):
    snap = turns(router, PG)
    turn = route(router, snap, "And a partial index?", "u2")
    again = Turn.model_validate_json(turn.model_dump_json())
    assert again == turn and again.messages == turn.messages


def test_replay_returns_stored_turn(router):
    snap = turns(router, PG)
    first = route(router, snap, "And a partial index?", "u2")
    snap, _ = record(router, snap, first, "Add a WHERE clause.")
    snap = turns(router, PASTA, snap=snap, prefix="later")  # the thread moves on
    replay = route(router, snap, "And a partial index?", "u2")
    assert replay.replayed and replay.answer == "Add a WHERE clause."
    assert replay.history == first.history
    assert replay.base_version == first.base_version
    assert replay.decision.target_message_id == first.decision.target_message_id
    assert replay.decision.saved_version == first.base_version + 1


def test_same_id_different_prompt_or_assistant_id_raises(router):
    snap = turns(router, PG)
    with pytest.raises(ValueError, match="different prompt"):
        route(router, snap, "something else", "u1")
    with pytest.raises(ValueError, match="assistant"):
        route(router, snap, PG[0], assistant_of(snap, "u1"))


def test_explicit_placement_is_kept_after_stale_reapply(router):
    snap = turns(router, PG, PASTA)
    a1 = assistant_of(snap, "u1")
    turn = route(router, snap, "how long does it take", "u3", reply_to=a1)
    assert turn.decision.decided_by == "explicit"
    snap2 = turns(router, ("Any tips for basil?", "Pinch the tops."), snap=snap,
                  prefix="other")
    _, plan = record(router, snap2, turn, "A few seconds.")
    assert plan.decision.stale and plan.decision.decided_by == "explicit"
    assert plan.decision.target_message_id == a1


def test_unknown_reply_to_raises(router):
    snap = turns(router, PG)
    with pytest.raises(ValueError):
        route(router, snap, "x", "u2", reply_to="nope")


# ------------------------------------------------------------ record

def test_record_sets_versions_and_answer(router):
    snap = turns(router, PG)
    turn = route(router, snap, "And a partial index?", "u2")
    _, plan = record(router, snap, turn, "Add a WHERE clause.")
    assert plan.expected_version == 1 and plan.decision.base_version == 1
    assert plan.decision.saved_version == 2 and not plan.decision.stale
    assert plan.turn.answer == "Add a WHERE clause."
    assert [n["message_id"] for n in plan.nodes][0] == "u2"
    assert plan.nodes[0]["routing"]["saved_version"] == 2


def test_stale_continue_becomes_fork(router):
    snap = turns(router, PG)
    a1 = assistant_of(snap, "u1")
    late = route(router, snap, "And a partial index?", "late")
    assert late.decision.action == "CONTINUE" and late.decision.target_message_id == a1
    # another turn continues a1 first
    other = route(router, snap, "What about a covering index?", "other")
    assert other.decision.target_message_id == a1
    snap, _ = record(router, snap, other, "Use INCLUDE.")
    _, plan = record(router, snap, late, "Add a WHERE clause.")
    d = plan.decision
    assert d.action == "FORK" and d.reclassified_from == "CONTINUE" and d.stale
    assert d.target_message_id == a1  # the target the history came from
    assert d.base_version == 1 and d.saved_version == plan.expected_version + 1 == 3


def test_stale_with_unchanged_action(router):
    snap = turns(router, PG)
    late = route(router, snap, PASTA[0], "late")  # NEW
    assert late.decision.action == "NEW"
    snap = turns(router, ("Any tips for basil?", "Pinch the tops."), snap=snap,
                 prefix="other")
    _, plan = record(router, snap, late, PASTA[1])
    assert plan.decision.stale and plan.decision.reclassified_from is None
    assert plan.decision.action == "NEW"


def test_record_to_unknown_or_user_target_raises(router):
    snap = turns(router, PG)
    turn = route(router, snap, "And a partial index?", "u2")
    for target in ("nope", "u1"):
        bad = turn.model_copy(update={"decision": turn.decision.model_copy(
            update={"target_message_id": target})})
        with pytest.raises(ValueError, match="not an assistant"):
            plan_record(snap, bad, "x", router=router)


def test_duplicate_record_returns_stored_answer(router):
    snap = turns(router, PG)
    turn = route(router, snap, "And a partial index?", "u2")
    snap, _ = record(router, snap, turn, "first answer")
    _, plan = record(router, snap, turn, "second answer")
    assert plan.duplicate is not None and plan.duplicate.answer == "first answer"
    assert plan.nodes == []


def test_record_with_different_prompt_same_id_raises(router):
    snap = turns(router, PG)
    turn = route(router, snap, "And a partial index?", "u1x")
    bad = turn.model_copy(update={"message_id": "u1"})
    with pytest.raises(ValueError, match="different prompt"):
        plan_record(snap, bad, "x", router=router)


def test_snapshot_of_another_thread_raises(router):
    snap = turns(router, PG)
    with pytest.raises(ValueError, match="snapshot is for thread"):
        plan_route(snap, "other", "hi", message_id="m", router=router)


# ------------------------------------------------------------ judge

def test_finish_route_applies_the_llm_check(router):
    snap = turns(router, ("who are you", "I'm an AI assistant."))
    plan = plan_route(snap, T, "can we use fastapi in that", message_id="u2",
                      router=router, judge=RoutingJudge(model_name="m"))
    assert plan.review_request is not None
    turn = finish_route(plan, answer="N", latency_ms=5, judge=RoutingJudge(model_name="m"),
                        router=router)
    assert turn.decision.action == "NEW" and turn.decision.decided_by == "llm"
    assert turn.history == [] and turn.decision.llm.latency_ms == 5
    failed = finish_route(plan, error="TimeoutError: timeout after 10.0 s",
                          judge=RoutingJudge(), router=router)
    assert failed.decision.decided_by == "rules" and failed.history
