"""Property-based storage tests (docs/test-plan.md, section 4).

A Hypothesis state machine drives BranchingChat with random sequences of
route, record, retry with the same message_id, explicit reply_to and
new_topic, replay, a reused id with another prompt, and two records at once,
on SQLite and Postgres. After every step:

- the stored thread is a tree (tests/stress/conftest.check_snapshot);
- every recorded turn is stored exactly once, nothing else is stored;
- each recorded turn's history is the stored path from its topic root to
  its parent;
- the version equals the number of saved turns and only goes up;
- a retry with the same message_id returns the stored turn and writes nothing;
- stale is set exactly when another turn was saved between route and record.

Prompts are real sentences plus arbitrary Unicode text, blank ones
included. NUL characters are left out: every store refuses them by design
(ValueError; test_routing_properties.py).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (RuleBasedStateMachine, initialize, invariant, precondition,
                                 rule, run_state_machine_as_test)

from branchy import ConversationTree
from branchy.turn import to_history

from stress_helpers import ANSWERS, MODEL, PG_DSN, PROMPTS, check_snapshot, drop_pg_schema

text = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    min_size=0, max_size=200)
prompts = st.one_of(st.sampled_from(PROMPTS), text)
answers = st.one_of(st.sampled_from(ANSWERS), text)


def machine_for(kind: str, workdir, schema: str | None):
    from branchy import BranchingChat
    from branchy.stores import PostgresStore, SQLiteStore

    class StoreMachine(RuleBasedStateMachine):
        @initialize()
        def setup(self):
            self.loop = asyncio.new_event_loop()
            self.thread = "h" + uuid.uuid4().hex[:16]
            self.chat = BranchingChat(model=MODEL, thread_id=self.thread)
            self.chat.store = (PostgresStore(PG_DSN, schema=schema, max_size=4)
                               if kind == "postgres" else
                               SQLiteStore(workdir / f"{self.thread}.sqlite3"))
            self.pending = []        # routed, not yet recorded
            self.recorded = {}       # message_id -> (Turn as routed, Turn as saved)
            self.version = 0
            self.n = 0

        def teardown(self):
            if hasattr(self, "loop"):
                self.loop.run_until_complete(self.chat.aclose())
                self.loop.close()

        def run(self, coro):
            return self.loop.run_until_complete(coro)

        def new_mid(self):
            self.n += 1
            return f"m{self.n}"

        def assistants(self):
            snap = self.run(self.chat.store.load(self.thread))
            return [] if snap is None else [n["message_id"] for n in snap["nodes"]
                                            if n["node_type"] == "assistant"]

        # ---------------------------------------------------- route

        def _route(self, prompt, **kw):
            turn = self.run(self.chat.route(prompt, message_id=self.new_mid(), **kw))
            assert not turn.replayed and turn.answer is None
            assert turn.base_version == self.version
            self.pending.append(turn)
            return turn

        @rule(prompt=prompts)
        def route(self, prompt):
            self._route(prompt)

        @rule(prompt=prompts, data=st.data())
        def route_reply_to(self, prompt, data):
            aids = self.assistants()
            if not aids:
                return
            target = data.draw(st.sampled_from(aids))
            turn = self._route(prompt, reply_to=target)
            assert turn.decision.target_message_id == target
            assert turn.decision.decided_by == "explicit"

        @rule(prompt=prompts)
        def route_new_topic(self, prompt):
            turn = self._route(prompt, new_topic=True)
            assert turn.decision.target_message_id is None and turn.decision.action == "NEW"

        # ---------------------------------------------------- record

        def _check_saved(self, routed, saved):
            d = saved.decision
            assert saved.answer is not None and not saved.replayed
            assert d.target_message_id == routed.decision.target_message_id
            assert d.base_version == routed.base_version
            # stale exactly when another turn was saved in between
            assert d.stale == (d.saved_version - 1 != d.base_version)
            self.recorded[routed.message_id] = (routed, saved)

        @precondition(lambda self: self.pending)
        @rule(data=st.data(), answer=answers)
        def record(self, data, answer):
            turn = self.pending.pop(data.draw(st.integers(0, len(self.pending) - 1)))
            before = self.version
            saved = self.run(self.chat.record(turn, answer))
            self.version += 1
            assert saved.decision.saved_version == self.version
            assert saved.decision.stale == (turn.base_version != before)
            self._check_saved(turn, saved)

        @precondition(lambda self: len(self.pending) >= 2)
        @rule(answer=answers)
        def record_two_at_once(self, answer):
            a, b = self.pending.pop(), self.pending.pop()

            async def both():
                return await asyncio.gather(self.chat.record(a, answer),
                                            self.chat.record(b, answer))
            sa, sb = self.run(both())
            self.version += 2
            assert {sa.decision.saved_version, sb.decision.saved_version} == {
                self.version - 1, self.version}
            self._check_saved(a, sa)
            self._check_saved(b, sb)

        @precondition(lambda self: self.recorded)
        @rule(data=st.data(), answer=answers)
        def retry_record(self, data, answer):
            mid = data.draw(st.sampled_from(sorted(self.recorded)))
            routed, saved = self.recorded[mid]
            v = self.run(self.chat.store.version(self.thread))
            again = self.run(self.chat.record(routed, answer + " (retry)"))
            assert again.replayed and again.answer == saved.answer
            assert again.decision.target_message_id == saved.decision.target_message_id
            assert self.run(self.chat.store.version(self.thread)) == v  # wrote nothing

        @precondition(lambda self: self.recorded)
        @rule(data=st.data())
        def replay_route(self, data):
            mid = data.draw(st.sampled_from(sorted(self.recorded)))
            routed, saved = self.recorded[mid]
            again = self.run(self.chat.route(routed.prompt, message_id=mid))
            assert again.replayed and again.answer == saved.answer
            assert again.history == routed.history

        @precondition(lambda self: self.recorded)
        @rule(data=st.data(), prompt=prompts)
        def reuse_id_with_other_prompt(self, data, prompt):
            mid = data.draw(st.sampled_from(sorted(self.recorded)))
            if prompt == self.recorded[mid][0].prompt:
                return
            with pytest.raises(ValueError):
                self.run(self.chat.route(prompt, message_id=mid))

        # ---------------------------------------------------- invariants

        @invariant()
        def stored_thread_is_consistent(self):
            if not hasattr(self, "loop"):
                return
            snap = self.run(self.chat.store.load(self.thread))
            facts = check_snapshot(snap, self.thread)
            assert sorted(facts["users"]) == sorted(self.recorded)  # none lost, none extra
            assert (snap["version"] if snap else 0) == self.version
            if snap is None:
                return
            tree = ConversationTree.from_dict(snap)
            for mid, (routed, saved) in self.recorded.items():
                parent = tree.messages[mid].parent_message_id
                assert routed.history == to_history(tree, parent)
                assert tree.messages[tree.messages[mid].child_message_ids[0]].content == saved.answer

    return StoreMachine


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_store_state_machine(kind, tmp_path, fake_llm):
    if kind == "postgres" and not PG_DSN:
        pytest.skip("BRANCHY_TEST_POSTGRES_DSN not set")
    schema = "hp_" + uuid.uuid4().hex[:12] if kind == "postgres" else None
    try:
        run_state_machine_as_test(
            machine_for(kind, tmp_path, schema),
            settings=settings(max_examples=60, stateful_step_count=30, deadline=None,
                              derandomize=True, database=None,
                              suppress_health_check=list(HealthCheck)))
    finally:
        if schema:
            asyncio.run(drop_pg_schema(schema))
