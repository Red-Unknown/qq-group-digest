# -*- coding: utf-8 -*-
"""OpenAI-compatible multi-provider AI client with failover and strict secret safety."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable, Sequence

from openai import OpenAI
from pydantic import BaseModel, Field

from ..config import AiProviderConfig, AiSettings

_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


class AiClientError(RuntimeError):
    """Base error for AI provider invocation failures."""


class AiAllProvidersFailedError(AiClientError):
    """Raised when every configured provider in the failover chain fails or lacks keys."""


class AiJsonResponse(BaseModel):
    """Structured JSON completion metadata without exposing credentials."""

    data: dict[str, Any] = Field(default_factory=dict)
    provider_used: str
    model: str
    total_tokens: int = 0
    latency_seconds: float = 0.0


def _default_client_factory(provider: AiProviderConfig, api_key: str) -> OpenAI:
    return OpenAI(
        api_key=api_key,
        base_url=provider.base_url,
        timeout=provider.timeout_seconds,
    )


def _parse_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty completion content")

    fenced = _CODE_FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1])
        if isinstance(parsed, dict):
            return parsed

    raise ValueError("Completion did not yield a JSON object")


class AiClient:
    """Multi-provider OpenAI-SDK router supporting DashScope quirks and failover."""

    def __init__(
        self,
        ai_settings: AiSettings,
        *,
        client_factory: Callable[[AiProviderConfig, str], Any] | None = None,
        max_retries_per_provider: int = 1,
        retry_backoff_seconds: float = 0.75,
    ) -> None:
        self.settings = ai_settings
        self._client_factory = client_factory or _default_client_factory
        self._max_retries = max(0, max_retries_per_provider)
        self._retry_backoff = max(0.0, retry_backoff_seconds)
        self._client_cache: dict[tuple[str, str], Any] = {}

    def text_providers(self) -> list[AiProviderConfig]:
        return [self.settings.text_primary, *self.settings.text_fallbacks]

    def vlm_providers(self) -> list[AiProviderConfig]:
        return [self.settings.vlm_primary]

    def _has_key(self, provider: AiProviderConfig) -> bool:
        return bool(os.environ.get(provider.api_key_env, "").strip())

    def has_text_provider(self) -> bool:
        return any(self._has_key(p) for p in self.text_providers())

    def has_vlm_provider(self) -> bool:
        return any(self._has_key(p) for p in self.vlm_providers())

    def available_provider_names(self) -> list[str]:
        seen: list[str] = []
        for p in [*self.text_providers(), *self.vlm_providers()]:
            if self._has_key(p) and p.name not in seen:
                seen.append(p.name)
        return seen

    def _get_client(self, provider: AiProviderConfig, api_key: str) -> Any:
        cache_key = (provider.name, provider.base_url)
        client = self._client_cache.get(cache_key)
        if client is None:
            client = self._client_factory(provider, api_key)
            self._client_cache[cache_key] = client
        return client

    def _build_kwargs(
        self,
        provider: AiProviderConfig,
        messages: list[dict[str, Any]],
    ) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": provider.model,
            "messages": messages,
            "max_tokens": provider.max_tokens,
        }
        if provider.temperature is not None:
            kwargs["temperature"] = provider.temperature
        if provider.supports_json_object:
            kwargs["response_format"] = {"type": "json_object"}
        if provider.extra_body:
            kwargs["extra_body"] = dict(provider.extra_body)
        return kwargs

    def complete_json(
        self,
        messages: list[dict[str, Any]],
        *,
        providers: Sequence[AiProviderConfig] | None = None,
    ) -> AiJsonResponse:
        """Invoke providers sequentially with retries until valid JSON object is returned."""
        chain = list(providers) if providers is not None else self.text_providers()
        errors: list[str] = []

        for provider in chain:
            api_key = os.environ.get(provider.api_key_env, "").strip()
            if not api_key:
                errors.append(f"{provider.name}: env {provider.api_key_env} unset")
                continue

            client = self._get_client(provider, api_key)
            kwargs = self._build_kwargs(provider, messages)

            for attempt in range(self._max_retries + 1):
                t0 = time.perf_counter()
                try:
                    resp = client.chat.completions.create(**kwargs)
                    content = resp.choices[0].message.content or ""
                    data = _parse_json_object(content)
                    usage = getattr(resp, "usage", None)
                    total_tokens = int(getattr(usage, "total_tokens", 0) or 0)
                    return AiJsonResponse(
                        data=data,
                        provider_used=f"{provider.name}/{provider.model}",
                        model=provider.model,
                        total_tokens=total_tokens,
                        latency_seconds=round(time.perf_counter() - t0, 3),
                    )
                except Exception as exc:
                    errors.append(
                        f"{provider.name}/{provider.model}#{attempt + 1}: {type(exc).__name__}"
                    )
                    if attempt < self._max_retries and self._retry_backoff > 0:
                        time.sleep(self._retry_backoff)

        raise AiAllProvidersFailedError("; ".join(errors) or "No AI providers configured")

    def complete_text_json(self, system_prompt: str, user_prompt: str) -> AiJsonResponse:
        """Complete a text prompt returning a parsed JSON object."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        return self.complete_json(messages, providers=self.text_providers())

    def complete_vision_json(
        self,
        image_data_url: str,
        prompt: str,
        *,
        system_prompt: str | None = None,
    ) -> AiJsonResponse:
        """Complete a multimodal image+text prompt returning a parsed JSON object."""
        messages: list[dict[str, Any]] = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": image_data_url}},
                    {"type": "text", "text": prompt},
                ],
            }
        )
        return self.complete_json(messages, providers=self.vlm_providers())
