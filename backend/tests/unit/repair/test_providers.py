"""Exercise the Groq transport and deterministic mock offline."""

import asyncio
import json
import logging

import httpx
import pytest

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

    monkeypatch.setattr(groq_provider, "DefaultAsyncHttpxClient", block_network)
    monkeypatch.setenv("GROQ_API_KEY", "offline-test-token")
    monkeypatch.setenv("GROQ_MODEL", "offline-test-model")


def _transport(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.AsyncClient]:
    clients: list[httpx.AsyncClient] = []

    def build_client(**kwargs) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(groq_provider, "DefaultAsyncHttpxClient", build_client)
    return clients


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

    clients = _transport(monkeypatch, handler)
    provider: LLMProvider = groq_provider.GroqProvider()
    assert asyncio.run(provider.complete(PROMPT)) == '{"rationale":"offline"}'
    assert len(clients) == 1 and clients[0].is_closed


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

    clients = _transport(monkeypatch, handler)
    with pytest.raises(ProviderError) as error:
        asyncio.run(groq_provider.GroqProvider().complete(PROMPT))

    assert error.value.code == code
    assert "private detail" not in str(error.value)
    assert calls == 1
    assert len(clients) == 1 and clients[0].is_closed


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


@pytest.mark.parametrize("stop", ["provider_timeout", "outer_timeout", "cancel"])
async def test_stalled_groq_request_respects_cancellation(monkeypatch, stop):
    entered = asyncio.Event()
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        entered.set()
        await asyncio.Future()

    clients = _transport(monkeypatch, handler)
    if stop == "provider_timeout":
        monkeypatch.setattr(groq_provider, "_TIMEOUT_SECONDS", 0.05)
        with pytest.raises(ProviderError) as error:
            await groq_provider.GroqProvider().complete(PROMPT)
        assert error.value.code == ProviderErrorCode.TIMEOUT
    elif stop == "outer_timeout":
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as outer:

                async def expire_outer_on_send():
                    await entered.wait()
                    outer.reschedule(asyncio.get_running_loop().time())

                trigger = asyncio.create_task(expire_outer_on_send())
                try:
                    await groq_provider.GroqProvider().complete(PROMPT)
                finally:
                    trigger.cancel()
                    await asyncio.gather(trigger, return_exceptions=True)
    else:
        request_task = asyncio.create_task(groq_provider.GroqProvider().complete(PROMPT))
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
        finally:
            request_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request_task

    assert calls == 1
    assert len(clients) == 1 and clients[0].is_closed


async def test_groq_response_reads_share_the_same_deadline(monkeypatch):
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0.0
    reads = []
    stream_closed = False

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal elapsed
            for chunk in (b"{", b'"ignored":', b"true}"):
                reads.append(chunk)
                elapsed += 0.4
                # Let an overdue timer and its cancellation run before yielding.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                yield chunk

        async def aclose(self):
            nonlocal stream_closed
            stream_closed = True

    clients = _transport(monkeypatch, lambda request: httpx.Response(200, stream=SlowBody()))
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    monkeypatch.setattr(groq_provider, "_TIMEOUT_SECONDS", 1.0)
    with pytest.raises(ProviderError) as error:
        await groq_provider.GroqProvider().complete(PROMPT)
    assert error.value.code == ProviderErrorCode.TIMEOUT
    assert len(reads) == 3
    assert stream_closed and clients[0].is_closed


async def test_groq_rejects_success_after_deadline_without_a_cancellation_checkpoint(monkeypatch):
    loop = asyncio.get_running_loop()
    real_time = loop.time
    elapsed = 0

    def handler(request):
        nonlocal elapsed
        elapsed = 21
        return httpx.Response(200, json=_completion("{}"))

    clients = _transport(monkeypatch, handler)
    monkeypatch.setattr(loop, "time", lambda: real_time() + elapsed)
    with pytest.raises(ProviderError) as error:
        await groq_provider.GroqProvider().complete(PROMPT)
    assert error.value.code == ProviderErrorCode.TIMEOUT
    assert clients[0].is_closed


async def test_groq_redirect_does_not_send_a_second_request(monkeypatch):
    paths = []

    def handler(request):
        paths.append(request.url.path)
        return httpx.Response(307, headers={"location": "/unexpected"})

    clients = _transport(monkeypatch, handler)
    with pytest.raises(ProviderError) as error:
        await groq_provider.GroqProvider().complete(PROMPT)
    assert error.value.code == ProviderErrorCode.API_ERROR
    assert paths == ["/openai/v1/chat/completions"]
    assert clients[0].is_closed


async def test_groq_sdk_debug_logging_does_not_disclose_repair_payload(monkeypatch, caplog):
    sdk_logger = logging.getLogger("groq._base_client")
    caplog.set_level(logging.DEBUG, logger=sdk_logger.name)
    secret_response = "private-response-marker"
    _transport(
        monkeypatch,
        lambda request: httpx.Response(
            500, headers={"x-private-detail": secret_response}, json={"error": {"message": secret_response}}
        ),
    )
    prompt = RepairPrompt(system="private-system-marker", user="private-user-marker")
    with pytest.raises(ProviderError) as error:
        await groq_provider.GroqProvider().complete(prompt)

    assert error.value.code == ProviderErrorCode.API_ERROR
    sdk_logger.debug("unrelated SDK request")
    assert "unrelated SDK request" in caplog.text
    for value in (prompt.system, prompt.user, secret_response, "offline-test-token"):
        assert value not in caplog.text
        assert value not in str(error.value)
