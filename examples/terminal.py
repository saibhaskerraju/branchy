"""Scratch terminal for trying branchy.  python examples/terminal.py
Commands: /tree  /why  /quit

Reads the model from the environment (set in .env.local):
LLM_MODEL, LLM_API_KEY, LLM_API_BASE (optional)."""

import asyncio
import json
import os

from branchy import BranchingChat


async def main() -> None:
    async with BranchingChat(
        model=os.environ["LLM_MODEL"],
        api_key=os.environ["LLM_API_KEY"],
        api_base=os.environ.get("LLM_API_BASE") or None,
        viewer=True,               # HTML viewer on/off
        viewer_port=8787,          # viewer port
    ) as chat:
        turn = None
        while True:
            # read input in a thread, so the viewer keeps serving meanwhile
            line = (await asyncio.to_thread(input, "> ")).strip()
            if line == "/quit":
                break
            if line == "/tree":
                print(await chat.show_tree())
            elif line == "/why":
                print(await chat.explain(turn) if turn else "no routing yet")
            elif line:
                turn = await chat.add_message(line)
                print(turn.answer)
                # the history the model got: the routed branch, oldest first
                print(json.dumps(turn.history, indent=2, ensure_ascii=False))
                print("  ", await chat.describe(turn))


if __name__ == "__main__":
    asyncio.run(main())
