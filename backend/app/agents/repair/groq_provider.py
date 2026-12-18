"""Groq adapter for the Repair Agent LLM interface."""

import asyncio
import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar

from groq import (
    APIConnectionError,
    APIError,
    APIResponseValidationError,
    APIStatusError,
    APITimeoutError,
    AsyncGroq,
    AuthenticationError,
    DefaultAsyncHttpxClient,
    RateLimitError,
)

from .provider import ProviderError, ProviderErrorCode, RepairPrompt

_TIMEOUT_SECONDS = 20.0
_MAX_COMPLETION_TOKENS = 2048
_REPAIR_REQUEST_ACTIVE = ContextVar("repair_groq_request_active", default=False)


def _allow_sdk_diagnostic(_: logging.LogRecord) -> bool:
    return not _REPAIR_REQUEST_ACTIVE.get()


# The SDK debug logger dumps request options, which include the Repair prompt.
# Scope the filter to this task so unrelated SDK requests retain their logging.
logging.getLogger("groq._base_client").addFilter(_allow_sdk_diagnostic)


@contextmanager
def _suppress_sdk_diagnostics():
    token = _REPAIR_REQUEST_ACTIVE.set(True)
    try:
        yield
    finally:
        _REPAIR_REQUEST_ACTIVE.reset(token)


class GroqProvider:
    """Use process environment configuration and one SDK request per call."""

    async def complete(self, prompt: RepairPrompt) -> str:
        api_key = os.environ.get("GROQ_API_KEY", "").strip()
        model = os.environ.get("GROQ_MODEL", "").strip()
        if not api_key or not model:
            raise ProviderError(
                ProviderErrorCode.CONFIGURATION,
                "Set GROQ_API_KEY and GROQ_MODEL before using Groq.",
            )

        # This bounds cooperative I/O. An event-loop stall or synchronous
        # decoding cannot be preempted, so also check the clock before returning.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _TIMEOUT_SECONDS
        try:
            with _suppress_sdk_diagnostics():
                async with asyncio.timeout_at(deadline):
                    async with DefaultAsyncHttpxClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as transport:
                        client = AsyncGroq(
                            api_key=api_key,
                            base_url="https://api.groq.com",
                            timeout=_TIMEOUT_SECONDS,
                            max_retries=0,
                            http_client=transport,
                            _strict_response_validation=True,
                        )
                        completion = await client.chat.completions.create(
                            model=model,
                            messages=[
                                {"role": "system", "content": prompt.system},
                                {"role": "user", "content": prompt.user},
                            ],
                            response_format={"type": "json_object"},
                            max_completion_tokens=_MAX_COMPLETION_TOKENS,
                        )
        except (TimeoutError, APITimeoutError):
            raise ProviderError(ProviderErrorCode.TIMEOUT, "Groq timed out.") from None
        except RateLimitError:
            raise ProviderError(ProviderErrorCode.RATE_LIMITED, "Groq rate limit reached.") from None
        except APIResponseValidationError:
            raise _malformed_response() from None
        except AuthenticationError:
            raise ProviderError(ProviderErrorCode.AUTHENTICATION, "Groq authentication failed.") from None
        except APIConnectionError:
            raise _unavailable() from None
        except APIError as error:
            if isinstance(error, APIStatusError) and error.status_code in (
                502,
                503,
                504,
            ):
                raise _unavailable() from None
            raise ProviderError(ProviderErrorCode.API_ERROR, "Groq request failed.") from None

        except (ValueError, RecursionError):
            raise _malformed_response() from None

        if not completion.choices:
            raise _malformed_response()
        choice = completion.choices[0]
        content = choice.message.content
        if choice.finish_reason != "stop" or not content:
            raise _malformed_response()
        try:
            response = json.loads(content)
        except (ValueError, RecursionError):
            raise _malformed_response() from None
        if not isinstance(response, dict):
            raise _malformed_response()
        if loop.time() >= deadline:
            raise ProviderError(ProviderErrorCode.TIMEOUT, "Groq timed out.")
        return content


def _unavailable() -> ProviderError:
    return ProviderError(ProviderErrorCode.UNAVAILABLE, "Groq is temporarily unavailable.")


def _malformed_response() -> ProviderError:
    return ProviderError(
        ProviderErrorCode.MALFORMED_RESPONSE,
        "Groq did not return a complete JSON object.",
    )
