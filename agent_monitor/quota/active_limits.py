"""Active quota fields must not invalidate the usage archive parser cache."""
from dataclasses import dataclass

from agent_monitor.contracts.usage import RateLimits


@dataclass(frozen=True)
class ActiveRateLimits(RateLimits):
    additional_windows: list[dict] | None = None
