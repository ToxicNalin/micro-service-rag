"""LLM providers behind one small interface: Claude (Anthropic SDK) or any OpenAI-compatible API."""

import logging
from collections.abc import AsyncIterator
from typing import Any, Protocol

from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from gateway_service.config import Settings

log = logging.getLogger(__name__)

# Adaptive thinking counts toward max_tokens. "low" keeps thinking short (and skips it on most simple
# requests), so the planner's 300 and the answer's 1500 tokens go to the reply, and answers start fast.
DEFAULT_EFFORT = "low"

# Server-side refusal fallback: if the model's safety classifiers decline, the API re-runs the request on
# a fallback model inside the same call. Only these models accept it (Haiku has no fallback).
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = frozenset(
    {"claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-1", "claude-fable-5-2"}
)


class LLMRefusal(RuntimeError):
    """The model declined the request (stop_reason "refusal"); callers treat it like any LLM failure."""


class LLM(Protocol):
    """What the planner and the chat pipeline need from a language model."""

    model: str

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        """Return the whole reply."""
        ...

    def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        """Yield the reply's text as it is generated."""
        ...


class AnthropicLLM:
    """Claude through the official Anthropic SDK."""

    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        effort: str = DEFAULT_EFFORT,
        client: Any = None,
    ) -> None:
        """An empty key means the SDK's own lookup (ANTHROPIC_API_KEY, ...); tests pass a stub client."""
        self.model = model
        self.effort = effort
        self.client = client or AsyncAnthropic(api_key=api_key or None)

    def _params(self, system: str, messages: list[dict], max_tokens: int) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.model,
            "system": system,
            "messages": messages,
            "max_tokens": max_tokens,
            "output_config": {"effort": self.effort},
        }
        if self.model in FALLBACK_MODELS:
            params.update(betas=[FALLBACK_BETA], fallbacks="default")
        return params

    def _check_stop(self, message: Any) -> None:
        stop = getattr(message, "stop_reason", None)
        if stop == "refusal":
            details = getattr(message, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            log.warning("llm refused", extra={"model": self.model, "category": category})
            raise LLMRefusal(f"the model declined the request ({category or 'no category'})")
        if stop == "max_tokens":
            log.warning("llm reply hit max_tokens", extra={"model": self.model})

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        """messages.create; joins the text blocks (a reply can start with thinking blocks)."""
        message = await self.client.beta.messages.create(**self._params(system, messages, max_tokens))
        self._check_stop(message)
        return "".join(block.text for block in message.content if block.type == "text")

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        """messages.stream; yields text deltas. Raises LLMRefusal at the end if the model declined."""
        async with self.client.beta.messages.stream(**self._params(system, messages, max_tokens)) as s:
            async for text in s.text_stream:
                yield text
            self._check_stop(await s.get_final_message())


class OpenAICompatibleLLM:
    """Any OpenAI-compatible chat API: OpenAI, Groq, Together, Ollama, ..."""

    def __init__(
        self, api_key: str | None, model: str, base_url: str | None = None, *, client: Any = None
    ) -> None:
        """An empty string from .env means "use the default" for both the key and the base URL."""
        self.model = model
        self.client = client or AsyncOpenAI(api_key=api_key or "not-needed", base_url=base_url or None)

    @staticmethod
    def _messages(system: str, messages: list[dict]) -> list[dict]:
        return [{"role": "system", "content": system}, *messages]

    async def complete(self, system: str, messages: list[dict], max_tokens: int = 512) -> str:
        """chat.completions.create with the system prompt as the first message."""
        resp = await self.client.chat.completions.create(
            model=self.model, messages=self._messages(system, messages), max_tokens=max_tokens
        )
        if not resp.choices:
            return ""
        return resp.choices[0].message.content or ""

    async def stream(self, system: str, messages: list[dict], max_tokens: int = 1024) -> AsyncIterator[str]:
        """stream=True; yields choices[0].delta.content (chunks without content are skipped)."""
        chunks = await self.client.chat.completions.create(
            model=self.model, messages=self._messages(system, messages), max_tokens=max_tokens, stream=True
        )
        async for chunk in chunks:
            if chunk.choices and chunk.choices[0].delta.content:
                yield chunk.choices[0].delta.content


def build_llm(settings: Settings, model: str) -> LLM:
    """The LLM for `llm_provider` ("anthropic" or "openai"); ValueError for anything else."""
    provider = settings.llm_provider.strip().lower()
    if provider == "anthropic":
        return AnthropicLLM(settings.anthropic_api_key, model)
    if provider == "openai":
        return OpenAICompatibleLLM(settings.openai_api_key, model, settings.llm_base_url)
    raise ValueError(f"unknown LLM_PROVIDER {settings.llm_provider!r} (use 'anthropic' or 'openai')")
