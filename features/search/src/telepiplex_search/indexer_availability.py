"""Take one Prowlarr availability snapshot for the card and the search."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from .adapters.prowlarr import INDEXER_STATUS_BUDGET
from .context import runtime_context
from .prowlarr_waves import normalize_indexers


@dataclass(frozen=True)
class IndexerAvailability:
    # None permits aggregate fallback. An empty tuple is a definitive stop.
    available: tuple[dict, ...] | None
    total: int | None = None
    error: str = ""

    @property
    def empty(self) -> bool:
        return self.available == ()

    @property
    def label(self) -> str:
        if self.available is None or self.total is None:
            return ""
        return f"Prowlarr 可用站点 {len(self.available)}/{self.total}"


async def discover_indexers(load_indexers, load_blocked, *, deadline: float) -> IndexerAvailability:
    """Fetch the enabled list and Prowlarr's block list concurrently."""
    remaining = max(0, deadline - asyncio.get_running_loop().time())

    async def blocked_ids():
        try:
            async with asyncio.timeout(min(INDEXER_STATUS_BUDGET, remaining / 2)):
                return await asyncio.to_thread(load_blocked)
        except Exception as exc:
            if runtime_context.logger:
                runtime_context.logger.warning(f"prowlarr_indexer_status_unavailable error={type(exc).__name__}")
            return None

    status = asyncio.create_task(blocked_ids())
    try:
        async with asyncio.timeout_at(deadline):
            try:
                rows = await asyncio.to_thread(load_indexers)
            except TimeoutError:
                raise
            except Exception as exc:
                return IndexerAvailability(None, error=type(exc).__name__)
            if rows is None:
                return IndexerAvailability(None)
            enabled = normalize_indexers(rows)
            if not enabled:
                if rows:
                    return IndexerAvailability(None, error="invalid_indexer_list")
                return IndexerAvailability((), 0)
            blocked = await status
            if blocked is None:
                # Keep the configured scope without claiming an online count.
                return IndexerAvailability(tuple(enabled))
            available = tuple(item for item in enabled if item["id"] not in blocked)
            return IndexerAvailability(available, len(enabled))
    finally:
        if not status.done():
            status.cancel()
            await asyncio.gather(status, return_exceptions=True)
