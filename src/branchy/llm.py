from __future__ import annotations

from typing import Optional

DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."

# A slower routing review keeps the rules' decision (ADR 0004).
JUDGE_TIMEOUT_S = 10.0


def describe_error(exc: BaseException, timeout: float = JUDGE_TIMEOUT_S) -> str:
    """The text stored as llm.error when a routing review's call fails."""
    if isinstance(exc, TimeoutError):  # asyncio.wait_for raises TimeoutError
        return f"TimeoutError: timeout after {timeout} s"
    return f"{type(exc).__name__}: {exc}"


class LiteLLMClient:
    """The one model a BranchingChat talks to, via litellm.completion — works
    with OpenAI, Anthropic, a LiteLLM proxy, Ollama, vLLM, etc. The model
    string is passed verbatim; provider prefixes (e.g. "anthropic/…" or
    "openai/…" for a custom api_base) follow litellm's rules.

    Used for the replies (areply) and for checking TENTATIVE routing
    decisions (acomplete; ADR 0004), both on litellm.acompletion.
    """

    def __init__(
        self,
        model: str,
        api_key: Optional[str] = None,
        api_base: Optional[str] = None,
        system_prompt: str = DEFAULT_SYSTEM_PROMPT,
        temperature: float = 0.0,
        **completion_kwargs,
    ) -> None:
        import litellm

        litellm.suppress_debug_info = True
        self._litellm = litellm
        self.model = model
        self.api_key = api_key
        self.api_base = api_base
        self.system_prompt = system_prompt
        self.temperature = temperature
        self.completion_kwargs = completion_kwargs

    def _kwargs(self, messages: list[dict], overrides: dict) -> dict:
        kwargs = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            **self.completion_kwargs,
            **overrides,
        }
        if self.api_key is not None:
            kwargs["api_key"] = self.api_key
        if self.api_base is not None:
            kwargs["api_base"] = self.api_base
        return kwargs

    async def acomplete(self, messages: list[dict], **overrides) -> str:
        """Chat messages in, the model's text out."""
        response = await self._litellm.acompletion(**self._kwargs(messages, overrides))
        return response.choices[0].message.content or ""

    async def areply(self, messages: list[dict]) -> str:
        """The assistant reply to messages: the routed history followed by the
        new user message. The system prompt is sent first."""
        return await self.acomplete(
            [{"role": "system", "content": self.system_prompt}, *messages]
        )
