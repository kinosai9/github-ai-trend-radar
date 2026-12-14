from github_ai_trend_radar.llm.client import FallbackLLMClient, LLMClient
from github_ai_trend_radar.llm.config import LLMConfig
from github_ai_trend_radar.llm.errors import (
    ERROR_AUTH_FAILED,
    ERROR_EMPTY_CONTENT,
    ERROR_PROVIDER_PARAMETER,
    ERROR_PROVIDER_POLICY_BLOCKED,
    ERROR_QUOTA_EXCEEDED,
    ERROR_RATE_LIMITED,
)
from github_ai_trend_radar.llm.errors import LLMResult
from github_ai_trend_radar.llm.providers.anthropic_compatible import (
    openai_to_anthropic_messages,
    parse_anthropic_content,
)
from github_ai_trend_radar.llm.providers.kimi_code import KimiCodeProvider


def test_new_and_old_env_fallback(monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("LLM_API_BASE", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "old-key")
    monkeypatch.setenv("OPENAI_API_BASE", "https://old.example/v1")
    monkeypatch.setenv("MODEL_NAME", "old-model")

    config = LLMConfig.from_env()

    assert config.api_key == "old-key"
    assert config.api_base == "https://old.example/v1"
    assert config.model == "old-model"


def test_research_llm_env_falls_back_to_general(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "general-key")
    monkeypatch.setenv("LLM_API_BASE", "https://general.example/v1")
    monkeypatch.setenv("LLM_MODEL", "general-model")
    for name in (
        "RESEARCH_LLM_API_KEY",
        "RESEARCH_LLM_API_BASE",
        "RESEARCH_LLM_MODEL",
        "RESEARCH_LLM_PROVIDER",
        "RESEARCH_LLM_API_STYLE",
    ):
        monkeypatch.delenv(name, raising=False)

    config = LLMConfig.from_research_env()

    assert config.api_key == "general-key"
    assert config.api_base == "https://general.example/v1"
    assert config.model == "general-model"


def test_research_llm_env_overrides_general(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "general-key")
    monkeypatch.setenv("LLM_API_BASE", "https://general.example/v1")
    monkeypatch.setenv("LLM_MODEL", "general-model")
    monkeypatch.setenv("RESEARCH_LLM_API_KEY", "research-key")
    monkeypatch.setenv("RESEARCH_LLM_API_BASE", "https://research.example/v1")
    monkeypatch.setenv("RESEARCH_LLM_MODEL", "research-model")
    monkeypatch.setenv("RESEARCH_LLM_TIMEOUT", "120")
    monkeypatch.setenv("RESEARCH_LLM_MAX_TOKENS", "4096")

    config = LLMConfig.from_research_env()

    assert config.api_key == "research-key"
    assert config.api_base == "https://research.example/v1"
    assert config.model == "research-model"
    assert config.timeout == 120
    assert config.max_tokens == 4096


def test_deep_research_llm_env_overrides_research_and_general(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "general-key")
    monkeypatch.setenv("RESEARCH_LLM_API_KEY", "research-key")
    monkeypatch.setenv("RESEARCH_LLM_MODEL", "research-model")
    monkeypatch.setenv("DEEP_RESEARCH_LLM_API_KEY", "deep-key")
    monkeypatch.setenv("DEEP_RESEARCH_LLM_MODEL", "deep-model")

    config = LLMConfig.from_research_env()

    assert config.api_key == "deep-key"
    assert config.model == "deep-model"


def test_moonshot_defaults(monkeypatch):
    monkeypatch.delenv("LLM_THINKING", raising=False)
    monkeypatch.delenv("LLM_TEMPERATURE", raising=False)
    config = LLMConfig(
        provider="moonshot",
        api_base="https://api.moonshot.ai/v1",
        model="kimi-k2.6",
    ).with_provider_defaults()

    assert config.thinking == "disabled"
    assert config.temperature == 0.6


def test_moonshot_thinking_enabled_temperature():
    config = LLMConfig(
        provider="moonshot",
        api_base="https://api.moonshot.ai/v1",
        model="kimi-k2.6",
        thinking="enabled",
        thinking_explicit=True,
    ).with_provider_defaults()

    assert config.temperature == 1.0


def test_openai_compatible_response_parse():
    class Response:
        status_code = 200

        def json(self):
            return {
                "choices": [{"message": {"content": "{\"ok\": true}"}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 3},
            }

    class Session:
        def post(self, *args, **kwargs):
            return Response()

    client = LLMClient(LLMConfig(api_key="key"), session=Session())
    result = client.complete_json([{"role": "user", "content": "hi"}])

    assert result.ok is True
    assert result.content == '{"ok": true}'
    assert result.usage == {"total_tokens": 3}


def test_deepseek_weekly_json_disables_thinking_and_retries_truncation_once():
    from types import SimpleNamespace

    payloads = []
    choices = iter([
        {"message": {"content": '{"items":[{"repo":"owner/'}, "finish_reason": "length"},
        {"message": {"content": '{"items":[{"repo":"owner/tool"}]}'}, "finish_reason": "stop"},
    ])

    class Session:
        def post(self, url, *, json, **kwargs):
            payloads.append(json)
            choice = next(choices)
            return SimpleNamespace(status_code=200, json=lambda: {"choices": [choice]})

    client = LLMClient(LLMConfig(
        api_key="test", api_base="https://api.deepseek.com/v1",
        model="deepseek-v4-flash", max_tokens=2048,
    ), session=Session())
    result = client.complete_json([{"role": "user", "content": "Return JSON"}], expected_field=("items", list))

    assert result.ok and result.finish_reason == "stop"
    assert [payload["max_tokens"] for payload in payloads] == [2048, 4096]
    assert all(payload["thinking"] == {"type": "disabled"} for payload in payloads)


def test_deepseek_successful_json_stops_after_one_request():
    from types import SimpleNamespace

    payloads = []

    class Session:
        def post(self, url, *, json, **kwargs):
            payloads.append(json)
            return SimpleNamespace(status_code=200, json=lambda: {
                "choices": [{"message": {"content": '{"items":[]}'}, "finish_reason": "stop"}],
            })

    client = LLMClient(LLMConfig(
        api_key="test", api_base="https://api.deepseek.com/v1",
        model="deepseek-v4-flash", thinking="auto",
    ), session=Session())
    assert client.complete_json([{"role": "user", "content": "Return JSON"}]).ok
    assert len(payloads) == 1
    assert "thinking" not in payloads[0]


def test_empty_content_with_reasoning_content():
    class Response:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "", "reasoning_content": "thinking"}}]}

    class Session:
        def post(self, *args, **kwargs):
            return Response()

    client = LLMClient(LLMConfig(api_key="key"), session=Session())
    result = client.complete_json([{"role": "user", "content": "hi"}])

    assert result.ok is False
    assert result.error_type == ERROR_EMPTY_CONTENT
    assert result.reasoning_content == "thinking"


def test_moonshot_provider_adds_thinking_disabled_body():
    class Response:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": "{\"ok\": true}"}}]}

    class Session:
        def __init__(self):
            self.payload = None

        def post(self, *args, **kwargs):
            self.payload = kwargs["json"]
            return Response()

    session = Session()
    config = LLMConfig(
        provider="moonshot",
        api_key="key",
        api_base="https://api.moonshot.ai/v1",
        model="kimi-k2.6",
    ).with_provider_defaults()
    LLMClient(config, session=session).complete_json([{"role": "user", "content": "hi"}])

    assert session.payload["thinking"] == {"type": "disabled"}
    assert session.payload["temperature"] == 0.6


def test_anthropic_messages_conversion_and_response_parse():
    system, messages = openai_to_anthropic_messages(
        [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "hello"},
        ]
    )

    assert system == "sys"
    assert messages == [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    assert parse_anthropic_content([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]) == "a\nb"


def test_kimi_code_anthropic_endpoint_adds_v1_messages():
    config = LLMConfig(
        provider="kimi_code",
        api_style="anthropic_compatible",
        api_base="https://api.kimi.com/coding/",
        model="kimi-for-coding",
    ).with_provider_defaults()

    assert KimiCodeProvider(config).messages_url == "https://api.kimi.com/coding/v1/messages"


def test_http_error_mapping():
    class Response:
        def __init__(self, status_code, message):
            self.status_code = status_code
            self.url = "https://example.test"
            self.text = message
            self._message = message

        def json(self):
            return {"error": {"message": self._message}}

    class Session:
        def __init__(self, response):
            self.response = response

        def post(self, *args, **kwargs):
            return self.response

    for status, message, expected in [
        (403, "forbidden", ERROR_AUTH_FAILED),
        (429, "rate limited", ERROR_RATE_LIMITED),
        (400, "invalid temperature", ERROR_PROVIDER_PARAMETER),
        (422, "invalid thinking", ERROR_PROVIDER_PARAMETER),
    ]:
        result = LLMClient(LLMConfig(api_key="key"), session=Session(Response(status, message))).complete_json(
            [{"role": "user", "content": "hi"}]
        )
        assert result.error_type == expected


def test_fallback_client_keeps_both_providers_when_timeout_overridden():
    primary = LLMClient(LLMConfig(api_key="primary", timeout=60))
    fallback = LLMClient(LLMConfig(api_key="fallback", timeout=45))

    overridden = FallbackLLMClient(primary, fallback).with_timeout(90)

    assert isinstance(overridden, FallbackLLMClient)
    assert overridden.primary.config.timeout == 90
    assert overridden.fallback.config.timeout == 90


def test_fallback_client_switches_after_quota_exceeded(caplog):
    class Primary:
        available = True
        model = "kimi"
        config = LLMConfig(api_key="primary")

        def complete_json(self, *args, **kwargs):
            return LLMResult(False, "", None, "kimi_code", "kimi", error_type=ERROR_QUOTA_EXCEEDED, error_message="quota")

    class Backup:
        available = True
        model = "deepseek"
        config = LLMConfig(api_key="fallback")

        def complete_json(self, *args, **kwargs):
            return LLMResult(True, '{"ok":true}', None, "openai_compatible", "deepseek")

    client = FallbackLLMClient(Primary(), Backup())
    result = client.complete_json([{"role": "user", "content": "hi"}])

    assert result.ok is True
    assert client.model == "deepseek"
    assert "LLM failover" in caplog.text


def test_fallback_client_switches_after_kimi_high_risk_policy_block():
    class Primary:
        available = True
        model = "kimi-for-coding"
        config = LLMConfig(provider="kimi_code", api_key="primary")

        def complete_json(self, *args, **kwargs):
            return LLMResult(
                False,
                "",
                None,
                "kimi_code",
                "kimi-for-coding",
                error_type=ERROR_PROVIDER_POLICY_BLOCKED,
                error_message="The request was rejected because it was considered high risk",
            )

    class Backup:
        available = True
        model = "deepseek-v4-flash"
        config = LLMConfig(api_key="fallback")

        def complete_json(self, *args, **kwargs):
            return LLMResult(True, '{"ok":true}', None, "openai_compatible", "deepseek-v4-flash")

    client = FallbackLLMClient(Primary(), Backup())
    assert client.complete_json([{"role": "user", "content": "hi"}]).ok is True
    assert client.last_call_diagnostics["failover_reason"] == ERROR_PROVIDER_POLICY_BLOCKED


def test_fallback_client_switches_after_kimi_empty_content():
    class Primary:
        available = True
        model = "kimi-for-coding"
        config = LLMConfig(provider="kimi_code", api_key="primary")

        def complete_json(self, *args, **kwargs):
            return LLMResult(
                False,
                "",
                None,
                "kimi_code",
                "kimi-for-coding",
                error_type=ERROR_EMPTY_CONTENT,
                error_message="Model returned reasoning_content but empty content",
                reasoning_content="internal reasoning",
            )

    class Backup:
        available = True
        model = "deepseek-v4-flash"
        config = LLMConfig(api_key="fallback")

        def complete_json(self, *args, **kwargs):
            return LLMResult(True, '{"ok":true}', None, "openai_compatible", "deepseek-v4-flash")

    client = FallbackLLMClient(Primary(), Backup())
    assert client.complete_json([{"role": "user", "content": "hi"}]).ok is True
    assert client.last_call_diagnostics["failover_reason"] == ERROR_EMPTY_CONTENT


def test_http_high_risk_mapping():
    from github_ai_trend_radar.llm.providers.base import classify_http_error

    assert classify_http_error(400, "The request was rejected because it was considered high risk") == ERROR_PROVIDER_POLICY_BLOCKED


def test_scoring_stage_reuses_report_fallback_when_dedicated_fallback_is_absent(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "kimi-key")
    monkeypatch.setenv("REPORT_LLM_FALLBACK_API_KEY", "deepseek-key")
    monkeypatch.setenv("REPORT_LLM_FALLBACK_MODEL", "deepseek-v4-flash")
    monkeypatch.delenv("SCORING_LLM_FALLBACK_API_KEY", raising=False)

    client = LLMClient.for_stage("scoring")

    assert isinstance(client, FallbackLLMClient)
    assert client.primary.config.api_key == "kimi-key"
    assert client.fallback.config.api_key == "deepseek-key"
    assert client.fallback.model == "deepseek-v4-flash"


def test_fallback_optional_empty_github_variables_use_defaults(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "kimi-key")
    monkeypatch.setenv("REPORT_LLM_FALLBACK_API_KEY", "deepseek-key")
    for suffix in ("API_STYLE", "TEMPERATURE", "MAX_TOKENS", "TIMEOUT", "THINKING"):
        monkeypatch.setenv(f"REPORT_LLM_FALLBACK_{suffix}", "")

    client = LLMClient.for_stage("report")

    assert isinstance(client, FallbackLLMClient)
    assert client.fallback.config.api_style == "openai_compatible"
    assert client.fallback.config.temperature == 0.6
    assert client.fallback.config.max_tokens == 2048
    assert client.fallback.config.timeout == 60.0
    assert client.fallback.config.thinking == "disabled"


def test_weekly_response_schema_failure_switches_to_fallback():
    def response(content):
        class Response:
            status_code = 200

            def json(self):
                return {"choices": [{"message": {"content": content}}]}

        return Response()

    responses = iter([response('{"projects": []}'), response('{"items": []}')])

    class Session:
        def post(self, *args, **kwargs):
            return next(responses)

    session = Session()
    client = FallbackLLMClient(
        LLMClient(LLMConfig(api_key="primary", model="primary"), session=session),
        LLMClient(LLMConfig(api_key="fallback", model="deepseek-v4-flash"), session=session),
    )
    result = client.complete_json([{"role": "user", "content": "Return items"}], expected_field=("items", list))
    assert result.ok
    assert result.model == "deepseek-v4-flash"
    assert client.last_call_diagnostics["failover_reason"] == "invalid_schema"
