"""Optional answer model for kb_answer: any OpenAI-compatible chat endpoint
(OpenAI, a LiteLLM gateway in front of Claude/Gemini/local models, vLLM...)."""
from __future__ import annotations

import httpx


class ChatModel:
    def __init__(self, base_url: str, api_key: str, model: str):
        self.base_url, self.api_key, self.model = base_url, api_key, model
        self._client = httpx.AsyncClient(timeout=120)

    async def complete(self, system: str, user: str, max_tokens: int = 1500) -> str:
        r = await self._client.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
            json={"model": self.model, "max_tokens": max_tokens, "temperature": 0,
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": user}]},
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


def make_chat_model(settings) -> ChatModel | None:
    if settings.llm_base_url and settings.llm_model:
        return ChatModel(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
    return None
