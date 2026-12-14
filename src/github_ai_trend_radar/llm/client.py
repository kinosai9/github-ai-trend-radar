"""Unified LLM client facade."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from typing import Any

import requests

from github_ai_trend_radar.llm.config import LLMConfig
from github_ai_trend_radar.llm.json_utils import parse_json_or_error
from github_ai_trend_radar.llm.errors import LLMResult
from github_ai_trend_radar.llm.errors import (
    ERROR_AUTH_FAILED,
    ERROR_EMPTY_CONTENT,
    ERROR_HTTP,
    ERROR_MISSING_API_KEY,
    ERROR_NETWORK,
    ERROR_PARSE_FAILED,
    ERROR_PROVIDER_PARAMETER,
    ERROR_PROVIDER_POLICY_BLOCKED,
    ERROR_QUOTA_EXCEEDED,
    ERROR_RATE_LIMITED,
    ERROR_TIMEOUT,
)
from github_ai_trend_radar.llm.providers.anthropic_compatible import AnthropicCompatibleProvider
from github_ai_trend_radar.llm.providers.kimi_code import KimiCodeProvider
from github_ai_trend_radar.llm.providers.moonshot import MoonshotProvider
from github_ai_trend_radar.llm.providers.openai_compatible import OpenAICompatibleProvider


LOGGER = logging.getLogger(__name__)


class LLMClient:
    def __init__(self, config: LLMConfig | None = None, *, session: requests.Session | None = None) -> None:
        self.config = config or LLMConfig.from_env()
        self.session = session
        self.provider = self._make_provider()
        self.last_call_diagnostics: dict[str, Any] = {}

    @property
    def available(self) -> bool:
        return self.config.api_key_present

    @property
    def model(self) -> str:
        return self.config.model

    def complete_text(self, messages: list[dict], **kwargs) -> LLMResult:
        result = self.provider.complete(messages, json_mode=False, **kwargs)
        self.last_call_diagnostics = _call_diagnostics(result, self.config.provider, self.model)
        return result

    def complete_json(self, messages: list[dict], *, expected_field=None, **kwargs) -> LLMResult:
        result = self.provider.complete(messages, json_mode=True, **kwargs)
        if result.ok:
            payload, error = parse_json_or_error(result.content)
            if not error and expected_field:
                key, field_type = expected_field
                if not isinstance(payload.get(key), field_type):
                    error = f"Missing or invalid JSON field: {key}"
                    result = replace(result, ok=False, error_type="invalid_schema", error_message=error)
            if error and result.ok:
                result = replace(result, ok=False, error_type=ERROR_PARSE_FAILED, error_message=error)
        self.last_call_diagnostics = _call_diagnostics(result, self.config.provider, self.model)
        return result

    def chat_json(self, *, system_prompt: str, user_payload: dict[str, Any], **kwargs: Any) -> LLMResult:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]
        return self.complete_json(messages, **kwargs)

    def with_timeout(self, timeout: float) -> "LLMClient":
        """Return an equivalent client with only its request timeout changed."""
        return LLMClient(replace(self.config, timeout=timeout), session=self.session)

    @classmethod
    def for_stage(cls, stage: str, *, session: requests.Session | None = None) -> "LLMClient | FallbackLLMClient":
        primary = LLMConfig.from_research_env() if stage == "deep_research" else LLMConfig.from_env(stage=stage)
        fallback_prefix = f"{stage.upper()}_LLM_FALLBACK_"
        env = os.environ
        # A stage-specific fallback wins over the shared report provider.
        if not env.get(fallback_prefix + "API_KEY", "").strip():
            fallback_prefix = "REPORT_LLM_FALLBACK_"
        fallback_key = env.get(fallback_prefix + "API_KEY", "").strip()
        if not fallback_key:
            return cls(primary, session=session)
        fallback = LLMConfig(
            provider=_env_or_default(env, fallback_prefix + "PROVIDER", "openai_compatible"),
            api_style=_env_or_default(env, fallback_prefix + "API_STYLE", "openai_compatible"),
            api_key=fallback_key,
            api_base=_env_or_default(env, fallback_prefix + "API_BASE", "https://api.deepseek.com/v1"),
            model=_env_or_default(env, fallback_prefix + "MODEL", "deepseek-chat"),
            temperature=_float_env(env, fallback_prefix + "TEMPERATURE", 0.6),
            max_tokens=_int_env(env, fallback_prefix + "MAX_TOKENS", 2048),
            timeout=_float_env(env, fallback_prefix + "TIMEOUT", 60.0),
            thinking=_env_or_default(env, fallback_prefix + "THINKING", "disabled"),
        ).with_provider_defaults()
        return FallbackLLMClient(cls(primary, session=session), cls(fallback, session=session))

    def _make_provider(self):
        if self.config.provider == "moonshot":
            return MoonshotProvider(self.config, session=self.session)
        if self.config.provider == "kimi_code" and self.config.api_style == "anthropic_compatible":
            return KimiCodeProvider(self.config, session=self.session)
        if self.config.api_style == "anthropic_compatible":
            return AnthropicCompatibleProvider(self.config, session=self.session)
        return OpenAICompatibleProvider(self.config, session=self.session)


def _env_or_default(env: dict[str, str], key: str, default: str) -> str:
    value = env.get(key, "").strip()
    return value or default


def _float_env(env: dict[str, str], key: str, default: float) -> float:
    try:
        return float(_env_or_default(env, key, str(default)))
    except ValueError:
        return default


def _int_env(env: dict[str, str], key: str, default: int) -> int:
    try:
        return int(_env_or_default(env, key, str(default)))
    except ValueError:
        return default


class FallbackLLMClient:
    """Use the primary provider until it is unavailable, then fail over once."""

    def __init__(self, primary: LLMClient, fallback: LLMClient) -> None:
        self.primary, self.fallback = primary, fallback
        self.active = primary
        self.last_call_diagnostics: dict[str, Any] = {}

    @property
    def available(self) -> bool:
        return self.primary.available or self.fallback.available

    @property
    def model(self) -> str:
        return self.active.model

    @property
    def config(self) -> LLMConfig:
        return self.active.config

    def complete_json(self, messages: list[dict], **kwargs) -> LLMResult:
        initial = self.active
        result = self.active.complete_json(messages, **kwargs)
        fallback_attempted = self._should_fail_over(result)
        initial_failure = result if fallback_attempted else None
        if fallback_attempted:
            result = self.active.complete_json(messages, **kwargs)
        self.last_call_diagnostics = _call_diagnostics(
            result,
            initial.config.provider,
            initial.model,
            fallback_attempted=fallback_attempted,
            initial_failure=initial_failure,
        )
        return result

    def complete_text(self, messages: list[dict], **kwargs) -> LLMResult:
        initial = self.active
        result = self.active.complete_text(messages, **kwargs)
        fallback_attempted = self._should_fail_over(result)
        initial_failure = result if fallback_attempted else None
        if fallback_attempted:
            result = self.active.complete_text(messages, **kwargs)
        self.last_call_diagnostics = _call_diagnostics(
            result,
            initial.config.provider,
            initial.model,
            fallback_attempted=fallback_attempted,
            initial_failure=initial_failure,
        )
        return result

    def chat_json(self, *, system_prompt: str, user_payload: dict[str, Any], **kwargs: Any) -> LLMResult:
        messages = [{"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)}]
        return self.complete_json(messages, **kwargs)

    def with_timeout(self, timeout: float) -> "FallbackLLMClient":
        """Keep both provider branches when a CLI timeout overrides defaults."""
        client = FallbackLLMClient(
            self.primary.with_timeout(timeout),
            self.fallback.with_timeout(timeout),
        )
        if self.active is self.fallback:
            client.active = client.fallback
        return client

    def _should_fail_over(self, result: LLMResult) -> bool:
        recoverable_errors = {
            ERROR_QUOTA_EXCEEDED,
            ERROR_RATE_LIMITED,
            ERROR_AUTH_FAILED,
            ERROR_PROVIDER_POLICY_BLOCKED,
            ERROR_EMPTY_CONTENT,
            ERROR_HTTP,
            ERROR_MISSING_API_KEY,
            ERROR_NETWORK,
            ERROR_PARSE_FAILED,
            ERROR_PROVIDER_PARAMETER,
            ERROR_TIMEOUT,
            "invalid_schema",
        }
        if (
            result.ok
            or result.error_type not in recoverable_errors
            or self.active is not self.primary
            or not self.fallback.available
        ):
            return False
        LOGGER.warning(
            "LLM failover: provider=%s model=%s error_type=%s -> provider=%s model=%s",
            self.primary.config.provider,
            self.primary.model,
            result.error_type,
            self.fallback.config.provider,
            self.fallback.model,
        )
        self.active = self.fallback
        return True


def _call_diagnostics(
    result: LLMResult,
    initial_provider: str,
    initial_model: str,
    *,
    fallback_attempted: bool = False,
    initial_failure: LLMResult | None = None,
) -> dict[str, Any]:
    """Capture compact routing facts without retaining prompts or response bodies."""

    return {
        "initial_provider": initial_provider,
        "initial_model": initial_model,
        "provider": result.provider,
        "model": result.model,
        "fallback_attempted": fallback_attempted,
        "failover_reason": initial_failure.error_type if initial_failure else None,
        "initial_error_message": initial_failure.error_message if initial_failure else None,
        "ok": result.ok,
        "error_type": result.error_type,
        "error_message": result.error_message,
        "finish_reason": result.finish_reason,
    }
