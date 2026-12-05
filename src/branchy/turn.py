"""The Turn value: one routed (and later recorded) user message (design 0005).

A Turn holds no reference to a chat object, store or tree, so it can be
serialised and recorded by another process. It is trusted server-side state:
do not send it through clients.
"""

from __future__ import annotations

import re
from typing import Optional

from pydantic import BaseModel, Field, computed_field

from .router import RoutingDecision
from .tree import ConversationTree

ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def check_id(value: str, name: str = "message_id") -> str:
    """value if it is a valid thread or message id, else ValueError."""
    if not isinstance(value, str) or not ID_PATTERN.fullmatch(value):
        raise ValueError(
            f"{name} must match ^[A-Za-z0-9._:-]{{1,128}}$, got {value!r}"
        )
    return value


def check_text(value: str, name: str) -> str:
    """value if it can be stored, else ValueError. A NUL character is refused
    on every store: Postgres TEXT cannot hold it, and the stores must agree."""
    if "\x00" in value:
        raise ValueError(f"{name} contains a NUL character (\\x00), which cannot be stored")
    return value


def to_history(tree: ConversationTree, target_id: Optional[str]) -> list[dict]:
    """The branch ending at target_id as [{"role", "content"}], oldest first.
    Empty for a new topic (target_id None)."""
    if target_id is None:
        return []
    return [{"role": n.node_type, "content": n.content}
            for n in tree.get_path_to_root(target_id)]


class Turn(BaseModel):
    """A routed user message. route() returns one; record() saves it."""

    thread_id: str
    message_id: str  # the user message id, caller-supplied or generated
    prompt: str
    decision: RoutingDecision  # after the LLM check, if it ran
    base_version: int  # the thread's stored version when it was routed
    history: list[dict] = Field(default_factory=list)  # without the prompt
    replayed: bool = False  # route() found the turn already stored
    answer: Optional[str] = None  # None until recorded

    @computed_field  # type: ignore[prop-decorator]
    @property
    def messages(self) -> list[dict]:
        """history plus the prompt as a user message: what the model gets."""
        return [*self.history, {"role": "user", "content": self.prompt}]
