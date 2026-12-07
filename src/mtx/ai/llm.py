"""Client for the local OpenAI-compatible model server (llama.cpp)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

import aiohttp

from mtx.ai.resources import HostState, host_state, refusal
from mtx.config import AIConfig


class LLMUnavailable(RuntimeError):
    pass


class ChatModel(Protocol):
    async def complete(self, system: str, user: str, max_tokens: int | None = None) -> str: ...


class LocalChatModel:
    def __init__(self, config: AIConfig, state: Callable[[], HostState] = host_state) -> None:
        self.config = config
        self._state = state

    async def complete(self, system: str, user: str, max_tokens: int | None = None) -> str:
        why = refusal(self._state(), self.config.gpu_temp_limit_c, self.config.min_mem_available_gb)
        if why:
            raise LLMUnavailable(why)
        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "max_tokens": max_tokens or self.config.max_tokens,
            "temperature": 0.4,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        timeout = aiohttp.ClientTimeout(total=self.config.timeout_s)
        try:
            async with (
                aiohttp.ClientSession(timeout=timeout) as session,
                session.post(self.config.endpoint, json=body) as resp,
            ):
                if resp.status != 200:
                    raise LLMUnavailable(f"model server answered HTTP {resp.status}")
                data = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise LLMUnavailable(f"model server unreachable: {type(exc).__name__}") from exc
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMUnavailable("model server returned an unexpected body") from exc
        return str(content or "")
