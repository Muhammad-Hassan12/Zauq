from __future__ import annotations
from dataclasses import dataclass, field


@dataclass
class SearchResult:
    """
    Normalized search result.
    All providers (Serper, arXiv, future providers) produce this format.
    """
    title: str
    url: str
    snippet: str
    position: int = 0
    source: str = "serper"
    published_at: str | None = None
    authors: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)

    def to_text(self, include_url: bool = True) -> str:
        """One-line text summary suitable for LLM context injection."""
        url_part = f" ({self.url})" if include_url else ""
        date_part = f" [{self.published_at}]" if self.published_at else ""
        return f"{self.title}{date_part}{url_part}: {self.snippet}"


@dataclass
class SearchResponse:
    """
    Aggregated results from one search call.
    """
    query: str
    results: list[SearchResult] = field(default_factory=list)
    category: str = "all"
    provider: str = "serper"
    from_cache: bool = False
    error: str | None = None
    search_calls: int = 1
    answer_box: dict | None = None
    knowledge_graph: dict | None = None
    people_also_ask: list[str] = field(default_factory=list)
    freshness: str | None = None
    quota_exhausted: bool = False

    @property
    def urls(self) -> list[str]:
        return [r.url for r in self.results if r.url]

    def to_context_block(self, max_results: int = 5) -> str:
        """
        Format results as a compact text block for LLM context injection.
        """
        if not self.results and not self.answer_box and not self.knowledge_graph:
            return ""
        lines = [f"### 🌐 Web Search Results for: {self.query}"]
        if self.knowledge_graph:
            kg_title = self.knowledge_graph.get("title") or ""
            kg_desc = self.knowledge_graph.get("description") or ""
            if kg_title or kg_desc:
                lines.append(f"• **Knowledge Summary (snippet only):** {kg_title} — {kg_desc}".strip(" —"))
        if self.answer_box:
            ab_text = self.answer_box.get("snippet") or self.answer_box.get("answer") or ""
            if ab_text:
                lines.append(f"• **Direct Answer Box (snippet only):** {ab_text}")
        for r in self.results[:max_results]:
            date_part = f" [{r.published_at}]" if r.published_at else ""
            authors_part = f" — {', '.join(r.authors[:4])}" if r.authors else ""
            lines.append(f"• **{r.title}**{date_part}{authors_part} ({r.url})\n  {r.snippet}")
        return "\n".join(lines)


@dataclass
class FetchResult:
    """
    Result of fetching and extracting content from a single URL.
    """
    url: str
    success: bool
    content: str = ""
    error: str | None = None
    method: str = "jina"     # "jina" | "direct" | "pdf" | "arxiv" | "blocked" | "cache"
    char_count: int = 0
    content_type: str = ""
    from_cache: bool = False

    def __post_init__(self) -> None:
        self.char_count = len(self.content)


@dataclass
class EvidenceItem:
    """Structured evidence excerpt extracted from a retrieved web source (Phase 10)."""
    claim: str
    source_url: str
    source_title: str
    excerpt: str
    fetched: bool = True
    published_at: str | None = None
    score: float = 0.0


@dataclass
class ResearchResult:
    """Structured output of a bounded deep research cycle (Phase 10)."""
    topic: str
    queries: list[str]
    evidence: list[EvidenceItem] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    context_text: str = ""
    total_chars: int = 0
    degraded: bool = False
    from_cache: bool = False
    error: str | None = None
    search_calls: int = 0
    pages_fetched: int = 0
    all_urls: list[str] = field(default_factory=list)
    fetched_urls: list[str] = field(default_factory=list)
    attempted_fetches: int = 0
    freshness: str | None = None
    quota_exhausted: bool = False
    providers_used: list[str] = field(default_factory=list)
