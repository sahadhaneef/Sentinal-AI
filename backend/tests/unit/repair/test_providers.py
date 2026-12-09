"""Exercise the Groq transport and deterministic mock offline."""

import asyncio
import json
from functools import partial

import httpx
import pytest
from groq import AsyncGroq

from backend.app.agents.repair import groq_provider
from backend.app.agents.repair.mock_provider import MockProvider
from backend.app.agents.repair.provider import (
    LLMProvider,
    ProviderError,
    ProviderErrorCode,
    RepairPrompt,
)

PROMPT = RepairPrompt(system="System instructions", user='{"source":[]}')


@pytest.fixture(autouse=True)
def offline_groq(monkeypatch: pytest.MonkeyPatch) -> None:
    def block_network(*args: object, **kwargs: object) -> None:
        pytest.fail("Groq client must use an offline transport")

    monkeypatch.setattr(groq_provider, "AsyncGroq", block_network)
    monkeypatch.setenv("GROQ_API_KEY", "offline-test-token")
    monkeypatch.setenv("GROQ_MODEL", "offline-test-model")


def _transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        groq_provider, "AsyncGroq", partial(AsyncGroq, http_client=client)
    )


def _completion(content: str, finish_reason: str = "stop") -> dict:
    return {
        "id": "offline",
        "created": 0,
        "model": "offline-test-model",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "finish_reason": finish_reason,
                "message": {"role": "assistant", "content": content},
            }
        ],
    }


def test_groq_sends_configured_model_and_separate_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer offline-test-token"
        assert body["model"] == "offline-test-model"
        assert body["messages"] == [
            {"role": "system", "content": PROMPT.system},
            {"role": "user", "content": PROMPT.user},
        ]
        assert body["response_format"] == {"type": "json_object"}
        assert body["max_completion_tokens"] == 2048
        return httpx.Response(200, json=_completion('{"rationale":"offline"}'))

    _transport(monkeypatch, handler)
    provider: LLMProvider = groq_provider.GroqProvider()
    assert asyncio.run(provider.complete(PROMPT)) == '{"rationale":"offline"}'


@pytest.mark.parametrize("variable", ["GROQ_API_KEY", "GROQ_MODEL"])
def test_missing_configuration(monkeypatch: pytest.MonkeyPatch, variable: str) -> None:
    monkeypatch.delenv(variable)
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))
    assert error.value.code == ProviderErrorCode.CONFIGURATION


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, ProviderErrorCode.AUTHENTICATION),
        (429, ProviderErrorCode.RATE_LIMITED),
        (500, ProviderErrorCode.API_ERROR),
        (502, ProviderErrorCode.UNAVAILABLE),
        (503, ProviderErrorCode.UNAVAILABLE),
        (504, ProviderErrorCode.UNAVAILABLE),
    ],
)
def test_groq_errors_are_sanitized_and_not_retried(
    monkeypatch: pytest.MonkeyPatch, status: int, code: ProviderErrorCode
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"error": {"message": "private detail"}})

    _transport(monkeypatch, handler)
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))

    assert error.value.code == code
    assert "private detail" not in str(error.value)
    assert calls == 1


def test_groq_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("private detail", request=request)

    _transport(monkeypatch, handler)
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))
    assert error.value.code == ProviderErrorCode.TIMEOUT


@pytest.mark.parametrize(
    "body",
    [
        {},
        _completion(""),
        _completion("not json"),
        _completion("[]"),
        _completion("{}", "length"),
    ],
)
def test_malformed_groq_response(monkeypatch: pytest.MonkeyPatch, body: dict) -> None:
    _transport(monkeypatch, lambda request: httpx.Response(200, json=body))
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))
    assert error.value.code == ProviderErrorCode.MALFORMED_RESPONSE


def test_groq_connection_failure_is_sanitized(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("private address", request=request)

    _transport(monkeypatch, handler)
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))
    assert error.value.code == ProviderErrorCode.UNAVAILABLE
    assert "private address" not in str(error.value)


def test_mock_returns_repeatable_responses_and_errors() -> None:
    provider: LLMProvider = MockProvider('{"rationale":"offline"}')
    assert asyncio.run(provider.complete(PROMPT)) == '{"rationale":"offline"}'
    assert asyncio.run(provider.complete(PROMPT)) == '{"rationale":"offline"}'

    provider = MockProvider(error_code=ProviderErrorCode.RATE_LIMITED)
    with pytest.raises(ProviderError) as error:
        asyncio.run(provider.complete(PROMPT))
    assert error.value.code == ProviderErrorCode.RATE_LIMITED
