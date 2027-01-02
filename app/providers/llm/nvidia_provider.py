# ============================================================================
# nvidia_provider.py
# LLM provider for NVIDIA NIM (OpenAI-compatible chat completions endpoint).
#
# - Uses NVIDIA_API_KEY from .env.
# - Model is configurable with NVIDIA_MODEL (default: qwen/qwen4-35b-a3b,
#   a 35B-parameter model with ~3B active parameters).
# - Returns the assistant's text content; intelligence_service validates JSON.
# - Hidden reasoning tokens are not returned to the caller.
# ============================================================================

import os
from typing import Any

import httpx

from app.providers.llm.base import LLMProvider, LLMProviderError

NVIDIA_CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"

# Small, fast model that worked with this account and follows JSON instructions.
DEFAULT_MODEL = "qwen/qwen4-35b-a3b"


class NVIDIAProvider(LLMProvider):
    @property
    def model_name(self) -> str:
        """Read the model name at call time so .env changes apply immediately."""
        return (os.getenv("NVIDIA_MODEL") or DEFAULT_MODEL).strip()

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 800,
        temperature: float = 0.2,
    ) -> str:
        if not system_prompt.strip() or not user_prompt.strip():
            raise LLMProviderError("System and user prompts are required")

        api_key = os.getenv("NVIDIA_API_KEY")
        if not api_key:
            raise LLMProviderError("NVIDIA_API_KEY is not configured")

        model = self.model_name
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            # Streaming is not needed for a single analysis response.
            "stream": False,
        }

        try:
            response = httpx.post(
                NVIDIA_CHAT_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                # Reasoning models can take several seconds before the answer.
                timeout=90,
            )
        except httpx.TimeoutException as exc:
            raise LLMProviderError("NVIDIA API request timed out") from exc
        except httpx.HTTPError as exc:
            raise LLMProviderError(
                f"NVIDIA API request failed: {exc}"
            ) from exc

        if response.status_code in (401, 403):
            raise LLMProviderError(
                "NVIDIA API rejected the key or this model is not enabled "
                f"for the account (HTTP {response.status_code})"
            )
        if response.status_code == 429:
            raise LLMProviderError("NVIDIA API rate limit / quota reached")
        if response.status_code != 200:
            raise LLMProviderError(
                f"NVIDIA API returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise LLMProviderError("NVIDIA API returned invalid JSON") from exc

        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list) or not choices:
            raise LLMProviderError("NVIDIA API returned no choices")

        first = choices[0] if isinstance(choices[0], dict) else {}
        message = first.get("message")
        content = message.get("content") if isinstance(message, dict) else None

        if not isinstance(content, str) or not content.strip():
            finish_reason = first.get("finish_reason")
            if finish_reason == "length":
                raise LLMProviderError(
                    "NVIDIA model ran out of tokens before writing an answer"
                )
            raise LLMProviderError("NVIDIA model returned an empty response")

        return content.strip()
