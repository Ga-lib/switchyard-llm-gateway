"""Groq, Gemini, Cloudflare, OpenRouter, Ollama and OpenAI share this format."""

from collections.abc import AsyncGenerator

from ..errors import ProviderError
from .base import Adapter, Json


class OpenAIAdapter(Adapter):
    path = "/chat/completions"

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.config.api_key}"}

    def _payload(self, request: Json, model: str) -> Json:
        payload = {k: v for k, v in request.items() if k not in self.config.drop_params}
        payload[self.config.max_tokens_field] = payload.pop("max_tokens")
        return {**payload, "model": model}

    async def complete(self, request: Json, model: str) -> Json:
        data = await self._post(self._payload(request, model))
        if data.get("error"):  # OpenRouter can send an error with status 200
            raise ProviderError("bad_response", "The provider sent an error as its answer.")
        choices = data.get("choices")
        if not choices or not isinstance(choices[0].get("message"), dict):
            raise ProviderError("bad_response", "The provider sent no answer.")
        return data

    async def stream(self, request: Json, model: str) -> AsyncGenerator[Json]:
        payload = self._payload(request, model)
        payload |= {"stream": True, "stream_options": {"include_usage": True}}
        async for event in self._events(payload):
            yield event
