"""branchy with your own model call (here the async OpenAI SDK).
python examples/openai_sdk.py      (pip install openai; not run in CI)

branchy routes each message and records the turn; the OpenAI client writes
the answer. Reads LLM_MODEL, LLM_API_KEY and LLM_API_BASE (optional), and uses
them for both: branchy's model only checks uncertain placements."""

import asyncio
import os

from openai import AsyncOpenAI

from branchy import BranchingChat


async def main() -> None:
    model = os.environ["LLM_MODEL"]
    key, base = os.environ["LLM_API_KEY"], os.environ.get("LLM_API_BASE") or None
    client = AsyncOpenAI(api_key=key, base_url=base)
    async with BranchingChat(model=model, api_key=key, api_base=base) as chat:
        while (line := (await asyncio.to_thread(input, "> ")).strip()) != "/quit":
            turn = await chat.route(line)  # the routed history, nothing written
            response = await client.chat.completions.create(
                model=model,
                messages=[{"role": "system", "content": "Be brief."}, *turn.messages],
            )
            turn = await chat.record(turn, response.choices[0].message.content or "")
            print(turn.answer, "\n  ", await chat.describe(turn))


if __name__ == "__main__":
    asyncio.run(main())
