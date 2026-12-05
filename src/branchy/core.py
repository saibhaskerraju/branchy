"""The CPU work of route() and record(), with no I/O (design 0005, §6).

Each function takes a stored snapshot (a dict, as TreeStore.load returns it,
or None for a thread with no turns), builds a private ConversationTree from
it, and returns a plan. Nothing here awaits, locks or writes: BranchingChat
loads the snapshot, runs these functions in an executor, makes the LLM call
and saves the plan's rows.

    plan = plan_route(snapshot, thread_id, prompt, message_id=..., ...)
    # if plan.review_request (and no error): call the LLM, timed
    turn = finish_route(plan, answer=..., judge=..., router=...)
    ...
    plan = plan_record(snapshot, turn, final_answer, router=router)
    # store.save_turn(turn.thread_id, plan.tree_meta, plan.nodes,
    #                 plan.stickers, expected_version=plan.expected_version)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .router import RouterConfig, RoutingDecision, ThreadRouter, derive_state
from .router.judge import ReviewRequest, RoutingJudge
from .tree import ConversationTree
from .turn import Turn, check_id, to_history


@dataclass
class RoutePlan:
    """What plan_route found. turn is set only for a replay; otherwise the
    other fields carry the routing to finish_route."""

    turn: Optional[Turn] = None
    tree: Optional[ConversationTree] = None
    thread_id: str = ""
    message_id: str = ""
    prompt: str = ""
    decision: Optional[RoutingDecision] = None
    review_request: Optional[ReviewRequest] = None
    base_version: int = 0


@dataclass
class RecordPlan:
    """What plan_record found. duplicate is set only when the turn is
    already stored; otherwise the rows to save and the Turn as saved."""

    duplicate: Optional[Turn] = None
    expected_version: int = 0
    tree_meta: dict = field(default_factory=dict)
    nodes: list[dict] = field(default_factory=list)
    stickers: list[dict] = field(default_factory=list)
    decision: Optional[RoutingDecision] = None
    turn: Optional[Turn] = None  # the Turn as it will be stored, answer set


# ------------------------------------------------------------ helpers

def build_tree(snapshot: Optional[dict], thread_id: str) -> ConversationTree:
    """The thread's tree from its snapshot (empty when None)."""
    if snapshot is None:
        return ConversationTree(tree_id=thread_id)
    tree = ConversationTree.from_dict(snapshot)
    if tree.tree_id != thread_id:
        raise ValueError(
            f"snapshot is for thread {tree.tree_id!r}, not {thread_id!r}"
        )
    return tree


def _stored_turn(tree: ConversationTree, message_id: str, prompt: str) -> Optional[Turn]:
    """The stored turn with this user message id, None if there is none.
    ValueError if the id belongs to an assistant node or a different prompt."""
    node = tree.messages.get(message_id)
    if node is None:
        return None
    if node.node_type != "user":
        raise ValueError(f"message_id {message_id!r} is an assistant message id")
    if node.content != prompt:
        raise ValueError(
            f"message_id {message_id!r} is already stored with a different prompt"
        )
    parent = node.parent_message_id
    if node.routing:
        decision = RoutingDecision.model_validate(node.routing)
    else:  # a 0.4.0 node saved without a routing record
        decision = RoutingDecision(
            action="NEW" if parent is None else "SWITCH",
            target_message_id=parent, confidence="FIRM", decided_by="explicit",
            reason="stored without a routing record",
            topic_id=tree.root_of(parent) if parent else None,
        )
    answer = next((tree.messages[c].content for c in node.child_message_ids
                   if c in tree.messages
                   and tree.messages[c].node_type == "assistant"), None)
    return Turn(
        thread_id=tree.tree_id,
        message_id=message_id,
        prompt=prompt,
        decision=decision,
        base_version=(decision.base_version if decision.base_version is not None
                      else tree.version),
        history=to_history(tree, parent),
        replayed=True,
        answer=answer,
    )


def _check_target(tree: ConversationTree, target: Optional[str]) -> None:
    if target is None:
        return
    node = tree.messages.get(target)
    if node is None or node.node_type != "assistant":
        raise ValueError(
            f"target {target!r} is not an assistant message in thread {tree.tree_id!r}"
        )


# ------------------------------------------------------------ route

def plan_route(
    snapshot: Optional[dict],
    thread_id: str,
    prompt: str,
    *,
    message_id: str,
    reply_to: Optional[str] = None,
    new_topic: bool = False,
    router: ThreadRouter,
    judge: Optional[RoutingJudge] = None,
) -> RoutePlan:
    """Replay a stored turn, or route the prompt and prepare the LLM check."""
    check_id(thread_id, "thread_id")
    check_id(message_id, "message_id")
    tree = build_tree(snapshot, thread_id)
    stored = _stored_turn(tree, message_id, prompt)
    if stored is not None:
        return RoutePlan(turn=stored)
    decision = router.route(tree, prompt, reply_to=reply_to, new_topic=new_topic)
    request = judge.prepare(tree, prompt, decision, router) if judge else None
    return RoutePlan(tree=tree, thread_id=thread_id, message_id=message_id,
                     prompt=prompt, decision=decision, review_request=request,
                     base_version=tree.version)


def finish_route(
    plan: RoutePlan,
    *,
    answer: Optional[str] = None,
    error: Optional[str] = None,
    latency_ms: Optional[int] = None,
    judge: Optional[RoutingJudge] = None,
    router: ThreadRouter,
) -> Turn:
    """The Turn: the LLM check's result applied (when one ran), and the
    history of the chosen branch."""
    if plan.turn is not None:
        return plan.turn
    decision = plan.decision
    if plan.review_request is not None and judge is not None:
        decision = judge.conclude(plan.tree, decision, router, plan.review_request,
                                  answer=answer, error=error, latency_ms=latency_ms)
    decision = decision.model_copy(update={"base_version": plan.base_version})
    return Turn(
        thread_id=plan.thread_id,
        message_id=plan.message_id,
        prompt=plan.prompt,
        decision=decision,
        base_version=plan.base_version,
        history=to_history(plan.tree, decision.target_message_id),
    )


# ------------------------------------------------------------ record

def reapply(tree: ConversationTree, decision: RoutingDecision,
            config: RouterConfig) -> RoutingDecision:
    """The decision on a tree that moved since routing: the same target, the
    action and topic recomputed. Never routes again."""
    target = decision.target_message_id
    state = derive_state(tree, config.activity_decay)
    action = ThreadRouter._classify(tree, target, state)
    update: dict = {
        "stale": True,
        "action": action,
        "topic_id": state.root_of.get(target) if target else None,
    }
    if action != decision.action:
        update["reclassified_from"] = decision.action
        update["reason"] = (decision.reason + f" | stale: re-applied on version "
                            f"{tree.version}: {decision.action.lower()} -> "
                            f"{action.lower()}")
    return decision.model_copy(update=update)


def plan_record(
    snapshot: Optional[dict],
    turn: Turn,
    final_answer: str,
    *,
    router: ThreadRouter,
) -> RecordPlan:
    """The rows that save this turn on the current snapshot, or the stored
    turn when it is already saved (the first recorded answer wins)."""
    check_id(turn.thread_id, "thread_id")
    check_id(turn.message_id, "message_id")
    tree = build_tree(snapshot, turn.thread_id)
    stored = _stored_turn(tree, turn.message_id, turn.prompt)
    if stored is not None:
        return RecordPlan(duplicate=stored)

    decision = turn.decision
    _check_target(tree, decision.target_message_id)
    if tree.version != turn.base_version:
        decision = reapply(tree, decision, router.config)
    expected = tree.version
    decision = decision.model_copy(update={
        "base_version": turn.base_version,
        "saved_version": expected + 1,
    })

    uid = tree.add_message(
        user=turn.prompt,
        assistant=final_answer,
        parent_message_id=decision.target_message_id,
        tentative=decision.tentative,
        routing=decision.model_dump(),
        user_message_id=turn.message_id,
    )
    tree.refresh_stickers(terms_of=router.terms_of)
    user_node = tree.messages[uid]
    assistant_node = tree.messages[user_node.child_message_ids[0]]
    return RecordPlan(
        expected_version=expected,
        tree_meta={"seq": tree.seq, "active_root_id": tree.active_root_id},
        nodes=[user_node.model_dump(), assistant_node.model_dump()],
        stickers=[st.model_dump() for st in tree.stickers.values()],
        decision=decision,
        turn=turn.model_copy(update={"decision": decision, "answer": final_answer,
                                     "replayed": False}),
    )
