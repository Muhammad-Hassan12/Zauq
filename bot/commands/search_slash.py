import discord
import httpx
from discord import app_commands
from discord.ext import commands
from backend.config import settings
from bot.api import BACKEND_URL, api_client, format_backend_error

CATEGORY_ICONS = {
    "all": "🌐",
    "github": "💻",
    "arxiv": "📑",
    "docs": "📚",
    "wikipedia": "📖",
    "news": "📰",
}


def _split_markdown_safe(text: str, limit: int) -> list[str]:
    """Split text cleanly on paragraph/line/space boundaries without slicing markdown links."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        window = remaining[:limit]
        split_at = window.rfind("\n\n")
        if split_at < limit // 3:
            split_at = window.rfind("\n")
        if split_at < limit // 3:
            split_at = window.rfind(" ")
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    return [c for c in chunks if c]


def _build_search_embed(query: str, cat_val: str, deep: bool, data: dict) -> tuple[discord.Embed, list[str]]:
    icon = CATEGORY_ICONS.get(cat_val, "🌐")
    response_text = data.get("response", "No response received.")
    provider = data.get("provider", "ai")
    model = data.get("model", "search-model")
    research_error = data.get("research_error")
    incomplete = bool(data.get("incomplete", False))
    meta = data.get("research_meta") or {}

    badge = "Deep Research" if deep else "Quick Search"
    chunks = _split_markdown_safe(response_text, 3950)
    first_chunk = chunks[0] if chunks else ""
    embed = discord.Embed(
        title=f"{icon} {badge}: \"{query[:45]}\"",
        description=first_chunk,
        color=discord.Color.orange() if (research_error or incomplete) else (discord.Color.blue() if not deep else discord.Color.teal()),
    )
    if research_error:
        embed.add_field(
            name="⚠️ Research Notice",
            value=str(research_error)[:500],
            inline=False,
        )

    footer_parts = [f"Category: {cat_val.upper()}"]
    if meta:
        q_run = meta.get("queries_run")
        p_ok = meta.get("pages_fetched")
        p_att = meta.get("attempted_fetches")
        src_prov = meta.get("provider")
        if src_prov:
            footer_parts.append(f"Source: {src_prov}")
        if q_run is not None:
            footer_parts.append(f"Q: {q_run}")
        if p_att:
            footer_parts.append(f"Pages: {p_ok}/{p_att}")
        if meta.get("from_cache"):
            footer_parts.append("Cached")
        if meta.get("degraded"):
            footer_parts.append("Partial snippets")
        if meta.get("quota_exhausted"):
            footer_parts.append("Quota limit")
        quota = meta.get("serper_quota") or {}
        if quota.get("daily_limit"):
            footer_parts.append(f"Quota: {quota.get('used', 0)}/{quota['daily_limit']}")

    tool_trace = data.get("tool_trace", [])
    tools_used = [t.get("tool") for t in tool_trace if t.get("tool")]
    if tools_used:
        footer_parts.append(f"Tools: {' → '.join(tools_used)}")
    footer_parts.append(f"{provider} ({model})")
    embed.set_footer(text=" • ".join(footer_parts)[:1024])
    return embed, chunks[1:]


async def _run_search_request(
    *,
    channel_id: str,
    guild_id: str | None,
    user_id: str,
    user_name: str,
    query: str,
    cat_val: str,
    deep: bool,
    bypass_cache: bool = False,
) -> tuple[int, dict | str]:
    deep_directive = (
        "Perform a thorough deep-research synthesis by reading and citing the attached multi-source full-page contents."
        if deep
        else "Provide a concise summary with citations."
    )
    payload = {
        "channel_id": channel_id,
        "guild_id": guild_id,
        "user_id": user_id,
        "user_name": user_name,
        "messages": [
            {
                "role": "user",
                "content": f"Please research and answer: \"{query}\". {deep_directive}",
            }
        ],
        "enable_web_search": True,
        "deep_search": deep,
        "search_category": cat_val,
        "search_query": query,
        "bypass_cache": bypass_cache,
    }
    async with api_client(timeout=180.0) as client:
        res = await client.post(f"{BACKEND_URL}/api/chat", json=payload)
        if res.status_code != 200:
            return res.status_code, format_backend_error(res)
        return 200, res.json()


class SearchFollowUpView(discord.ui.View):
    """Interactive follow-up buttons for /search embeds (restricted to initiator or admin)."""

    def __init__(
        self,
        *,
        initiator_id: str,
        query: str,
        category: str,
        deep: bool,
        sources: list[dict],
    ):
        super().__init__(timeout=300)
        self.initiator_id = str(initiator_id)
        self.query = query
        self.category = category
        self.deep = deep
        self.sources = sources or []
        self.message = None

        if self.deep:
            self.remove_item(self.dig_deeper_button)
        if not self.sources:
            self.remove_item(self.sources_button)

    async def on_timeout(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    def _is_authorized(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) == self.initiator_id:
            return True
        if interaction.guild and isinstance(interaction.user, discord.Member):
            return bool(interaction.user.guild_permissions.administrator)
        return False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._is_authorized(interaction):
            return True
        await interaction.response.send_message(
            "Only the user who ran this search or a server administrator can use these controls.",
            ephemeral=True,
        )
        return False

    @discord.ui.button(label="Sources", style=discord.ButtonStyle.secondary, emoji="📚")
    async def sources_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        lines = []
        for idx, s in enumerate(self.sources[:10], start=1):
            title = str(s.get("title") or s.get("url") or "Source")[:70]
            url = str(s.get("url") or "")
            date_txt = f" ({s['published_at']})" if s.get("published_at") else ""
            status = "Fetched" if s.get("fetched") else "Snippet only"
            lines.append(f"**{idx}.** [{title}]({url}){date_txt} — *{status}*")
        embed = discord.Embed(
            title=f"📚 Retrieved Sources ({len(lines)})",
            description="\n".join(lines)[:4000] if lines else "No source URLs recorded.",
            color=discord.Color.blurple(),
        )
        embed.set_footer(text="0 Serper credits used to display cached sources.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @discord.ui.button(label="Dig Deeper", style=discord.ButtonStyle.primary, emoji="🔍")
    async def dig_deeper_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        button.disabled = True
        await interaction.response.edit_message(view=self)
        followup_msg = await interaction.followup.send("🔍 *Running deeper multi-source research...*", wait=True)
        try:
            status, payload = await _run_search_request(
                channel_id=str(interaction.channel_id),
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                user_id=str(interaction.user.id),
                user_name=interaction.user.display_name,
                query=self.query,
                cat_val=self.category,
                deep=True,
                bypass_cache=False,
            )
            if status != 200:
                await followup_msg.edit(content=f"⚠️ Deep research failed ({status}): {payload}")
                return
            embed, overflow = _build_search_embed(self.query, self.category, True, payload)
            sources = (payload.get("research_meta") or {}).get("sources") or []
            new_view = SearchFollowUpView(
                initiator_id=self.initiator_id,
                query=self.query,
                category=self.category,
                deep=True,
                sources=sources,
            )
            await followup_msg.edit(content=None, embed=embed, view=new_view)
            new_view.message = followup_msg
            for chunk in overflow:
                for piece in _split_markdown_safe(chunk, 1900):
                    await interaction.followup.send(content=piece)
        except Exception as exc:
            await followup_msg.edit(content=f"❌ Deep research error: {exc}")

    @discord.ui.button(label="Refresh", style=discord.ButtonStyle.secondary, emoji="🔄")
    async def refresh_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        button.disabled = True
        await interaction.response.edit_message(view=self)
        followup_msg = await interaction.followup.send("🔄 *Refreshing live results (bypassing cache)...*", wait=True)
        try:
            status, payload = await _run_search_request(
                channel_id=str(interaction.channel_id),
                guild_id=str(interaction.guild_id) if interaction.guild_id else None,
                user_id=str(interaction.user.id),
                user_name=interaction.user.display_name,
                query=self.query,
                cat_val=self.category,
                deep=self.deep,
                bypass_cache=True,
            )
            if status != 200:
                await followup_msg.edit(content=f"⚠️ Refresh failed ({status}): {payload}")
                return
            embed, overflow = _build_search_embed(self.query, self.category, self.deep, payload)
            sources = (payload.get("research_meta") or {}).get("sources") or []
            new_view = SearchFollowUpView(
                initiator_id=self.initiator_id,
                query=self.query,
                category=self.category,
                deep=self.deep,
                sources=sources,
            )
            await followup_msg.edit(content=None, embed=embed, view=new_view)
            new_view.message = followup_msg
            for chunk in overflow:
                for piece in _split_markdown_safe(chunk, 1900):
                    await interaction.followup.send(content=piece)
        except Exception as exc:
            await followup_msg.edit(content=f"❌ Refresh error: {exc}")


class SearchSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="search", description="Search the live web with deep page roaming and domain filters")
    @app_commands.describe(
        query="The topic or question to search the internet for",
        deep="Enable Autonomous Deep Web Roaming (visits & reads top full pages)",
        category="Targeted domain filter (e.g. GitHub repos, ArXiv papers, Developer Docs)",
    )
    @app_commands.choices(category=[
        app_commands.Choice(name="🌐 All Web (General)", value="all"),
        app_commands.Choice(name="💻 GitHub (Code & Repos)", value="github"),
        app_commands.Choice(name="📑 ArXiv (Research Papers)", value="arxiv"),
        app_commands.Choice(name="📚 Developer Docs (APIs & Frameworks)", value="docs"),
        app_commands.Choice(name="📖 Wikipedia (Encyclopedia)", value="wikipedia"),
        app_commands.Choice(name="📰 News & Tech (Recent Updates)", value="news"),
    ])
    async def search_command(
        self,
        interaction: discord.Interaction,
        query: str,
        deep: bool = True,
        category: app_commands.Choice[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        channel_id = str(interaction.channel_id)
        guild_id = str(interaction.guild_id) if interaction.guild_id else None
        cat_val = category.value if category else "all"

        try:
            status, payload = await _run_search_request(
                channel_id=channel_id,
                guild_id=guild_id,
                user_id=str(interaction.user.id),
                user_name=interaction.user.display_name,
                query=query,
                cat_val=cat_val,
                deep=deep,
            )
            if status != 200:
                await interaction.followup.send(f"⚠️ Search failed ({status}): {payload}")
                return

            embed, overflow = _build_search_embed(query, cat_val, deep, payload)
            sources = (payload.get("research_meta") or {}).get("sources") or []
            view = SearchFollowUpView(
                initiator_id=str(interaction.user.id),
                query=query,
                category=cat_val,
                deep=deep,
                sources=sources,
            )
            view.message = await interaction.followup.send(embed=embed, view=view, wait=True)

            for chunk in overflow:
                for piece in _split_markdown_safe(chunk, 1900):
                    await interaction.followup.send(content=piece)

        except httpx.TimeoutException:
            await interaction.followup.send(
                "⏳ **Search Timed Out**: Gathering multi-source web intelligence took too long. "
                f"Please try again or use a faster model like Gemini Flash Lite via `/model set provider:gemini model:{settings.GEMINI_FALLBACK_MODEL}`!"
            )
        except Exception as e:
            err_msg = str(e) if str(e).strip() else (repr(e) or type(e).__name__)
            await interaction.followup.send(f"❌ Error communicating with search engine: {err_msg}")


async def setup(bot: commands.Bot):
    await bot.add_cog(SearchSlash(bot))
