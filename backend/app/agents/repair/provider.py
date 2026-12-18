"""Provider-independent contracts for Repair Agent model calls."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


@dataclass(frozen=True, slots=True)
class RepairPrompt:
    system: str
    user: str


class ProviderErrorCode(StrEnum):
    CONFIGURATION = "configuration"
    AUTHENTICATION = "authentication"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    API_ERROR = "api_error"
    MALFORMED_RESPONSE = "malformed_response"


class ProviderError(Exception):
    """A provider failure with a safe, provider-independent public message."""

    def __init__(self, code: ProviderErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class LLMProvider(Protocol):
    async def complete(self, prompt: RepairPrompt) -> str:
        """Return JSON object text or raise ProviderError."""
        ...
