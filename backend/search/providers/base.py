"""Protocol definition for pluggable Zauq search providers."""

from __future__ import annotations
from typing import Protocol, runtime_checkable
from backend.search.models import SearchResponse


@runtime_checkable
class SearchProvider(Protocol):
    @property
    def available(self) -> bool: ...

    async def search(
        self,
        query: str,
        category: str = "all",
        max_results: int | None = None,
        freshness: str | None = None,
    ) -> SearchResponse: ...
