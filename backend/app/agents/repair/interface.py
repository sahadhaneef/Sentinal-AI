"""Manager-facing interface for the Repair Agent."""

from typing import Protocol

from .models import RepairRequest, RepairResult


class RepairAgent(Protocol):
    """Produce one outcome per invocation. The caller owns workflow retries."""

    async def propose(self, request: RepairRequest) -> RepairResult:
        """Return a proposal or typed failure for the supplied snapshot."""
        ...
