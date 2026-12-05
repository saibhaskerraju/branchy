"""Routing records written by 0.4.0 (keys thread_id/threads) still load."""

from __future__ import annotations

from branchy import RoutingDecision

OLD_RECORD = {
    "action": "CONTINUE",
    "target_message_id": "a1",
    "confidence": "FIRM",
    "decided_by": "rules",
    "reason": "continues the active thread",
    "thread_id": "u1",
    "threads": [
        {"root_id": "u1", "best_rel": 0.7, "prior": 1.0, "score": 0.8, "eligible": True}
    ],
}


def test_old_keys_load_into_the_new_fields():
    d = RoutingDecision.model_validate(OLD_RECORD)
    assert d.topic_id == "u1"
    assert [t.root_id for t in d.topics] == ["u1"]
    assert d.stale is False and d.base_version is None and d.reclassified_from is None


def test_dump_uses_only_the_new_keys():
    dump = RoutingDecision.model_validate(OLD_RECORD).model_dump()
    assert dump["topic_id"] == "u1" and dump["topics"][0]["root_id"] == "u1"
    assert "thread_id" not in dump and "threads" not in dump


def test_new_keys_round_trip():
    d = RoutingDecision.model_validate(OLD_RECORD)
    again = RoutingDecision.model_validate(d.model_dump())
    assert again == d


def test_stored_tree_with_old_records_loads(tmp_path):
    from branchy import ConversationTree

    tree = ConversationTree(tree_id="t")
    uid = tree.add_message(user="hello", assistant="hi", parent_message_id=None,
                           routing=OLD_RECORD)
    loaded = ConversationTree.from_dict(tree.to_dict())
    routing = loaded.messages[uid].routing
    d = RoutingDecision.model_validate(routing)
    assert d.topic_id == "u1"
