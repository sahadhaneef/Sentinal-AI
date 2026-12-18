"""Deterministic model responses for offline Repair Agent development."""

from .provider import ProviderError, ProviderErrorCode, RepairPrompt


class MockProvider:
    """Replay a supplied JSON object response or a selected provider failure."""

    def __init__(
        self,
        response: str = "{}",
        *,
        error_code: ProviderErrorCode | None = None,
    ) -> None:
        self._response = response
        self._error_code = error_code

    async def complete(self, prompt: RepairPrompt) -> str:
        if self._error_code is not None:
            raise ProviderError(self._error_code, "Mock provider failure.")
        return self._response
