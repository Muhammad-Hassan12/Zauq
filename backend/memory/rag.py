import logging
import re
from typing import List, Dict, Any
from backend.config import settings
from backend.memory.db import db_helper
from backend.memory.embeddings import embedding_client

logger = logging.getLogger("zauq.rag")

_LORE_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "has", "had",
    "are", "was", "were", "what", "when", "where", "which", "who", "how", "why",
    "you", "your", "our", "about", "into", "can", "will", "just", "like", "does",
    "did", "not", "but", "all", "any", "some", "been", "being", "than", "then",
})


def _extract_lexical_tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[^\W_]{3,}", (text or "").lower())
        if t not in _LORE_STOP_WORDS
    }


def _lexical_lore_filter(rows: List[Dict[str, Any]], query_text: str, top_k: int) -> List[Dict[str, Any]]:
    """Strict keyword overlap fallback used ONLY when embeddings are unavailable or RPC fails."""
    q_tokens = _extract_lexical_tokens(query_text)
    if not q_tokens:
        return []

    scored: List[tuple[int, Dict[str, Any]]] = []
    for row in rows:
        content = str(row.get("content") or "")
        c_tokens = _extract_lexical_tokens(content)
        overlap = q_tokens & c_tokens
        if len(overlap) >= 2 or any(len(tok) >= 5 for tok in overlap):
            scored.append((len(overlap), row))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in scored[:top_k]]


async def add_server_lore(guild_id: str, source_type: str, content: str) -> Dict[str, Any]:
    if not db_helper.supabase:
        return {}

    embedding = await embedding_client.get_embedding(content)
    payload: Dict[str, Any] = {
        "guild_id": guild_id,
        "source_type": source_type,
        "content": content,
    }
    if any(v != 0.0 for v in embedding):
        payload["embedding"] = embedding
    res = await db_helper._run_db(
        lambda: db_helper.supabase.table("server_lore").insert(payload).execute(),
        op_name="add_server_lore",
    )
    return res.data[0] if res.data else payload


async def search_server_lore(guild_id: str, query_text: str, top_k: int = 3) -> List[Dict[str, Any]]:
    if not db_helper.supabase or not guild_id or not (query_text or "").strip():
        return []

    threshold = float(getattr(settings, "LORE_MATCH_THRESHOLD", 0.58))
    try:
        query_embedding = await embedding_client.get_embedding(query_text)
        has_real_embedding = any(v != 0.0 for v in query_embedding)

        if has_real_embedding:
            try:
                rpc_res = await db_helper._run_db(
                    lambda: db_helper.supabase.rpc(
                        "match_server_lore",
                        {
                            "query_embedding": query_embedding,
                            "match_guild_id": guild_id,
                            "match_threshold": threshold,
                            "match_count": top_k,
                        },
                    ).execute(),
                    op_name="match_server_lore",
                )
                # When vector search succeeds cleanly, honor an empty result instead of
                # dumping unrelated lore rows into every chat turn.
                if rpc_res is not None:
                    return rpc_res.data or []
            except Exception as rpc_err:
                logger.info(f"RPC match_server_lore unavailable; falling back to lexical match: {rpc_err}")

        # Strict lexical overlap fallback (only when embeddings are zero or RPC failed)
        res = await db_helper._run_db(
            lambda: db_helper.supabase.table("server_lore")
                .select("lore_id, guild_id, source_type, content")
                .eq("guild_id", guild_id)
                .limit(50)
                .execute(),
            default=None,
            degrade_on_error=True,
            op_name="search_server_lore_table",
        )
        rows = res.data if (res and res.data) else []
        return _lexical_lore_filter(rows, query_text, top_k=top_k)
    except Exception as e:
        logger.warning(f"Failed to query server lore: {e}")
        return []


async def get_lore_context_prompt(guild_id: str, query_text: str) -> str:
    if not guild_id or not (query_text or "").strip():
        return ""

    combined: List[Dict[str, Any]] = []
    seen_keys: set[str] = set()

    scopes = [guild_id]
    if guild_id != "global":
        scopes.append("global")

    for scope in scopes:
        items = await search_server_lore(scope, query_text, top_k=3)
        for item in items:
            dedup_key = str(item.get("lore_id") or item.get("content", "").strip().lower())
            if dedup_key and dedup_key not in seen_keys:
                seen_keys.add(dedup_key)
                combined.append(item)

    if not combined:
        return ""

    # Rank by similarity if provided, keeping top 3 overall
    combined.sort(key=lambda x: float(x.get("similarity") or 0.0), reverse=True)
    top_items = combined[:3]
    formatted_lore = "\n".join(
        [f"- [{item.get('source_type', 'lore').upper()}]: {item['content']}" for item in top_items]
    )
    return (
        "\n\n[Server Lore & Grounded Knowledge Base — use ONLY if relevant to the user's question; "
        f"never volunteer unrelated lore]:\n{formatted_lore}"
    )
