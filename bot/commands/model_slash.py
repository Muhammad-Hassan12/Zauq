import discord
from discord import app_commands
from discord.ext import commands
from backend.config import settings
from backend.models.catalog import PROVIDERS, get_models_for_provider, get_provider
from bot.auth import check_admin_authorization, make_denied_embed
from bot.api import BACKEND_URL, api_client, format_backend_error


class ModelSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    model_group = app_commands.Group(name="model", description="Configure AI model tiers, providers, tunnels, and server defaults")

    @model_group.command(name="status", description="Check active model tier and provider for this channel or server")
    async def model_status(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        channel_id = str(interaction.channel_id)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "dm"

        try:
            async with api_client(timeout=10.0) as client:
                res = await client.get(f"{BACKEND_URL}/api/model/status", params={"channel_id": channel_id, "guild_id": guild_id})
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Error fetching status: {format_backend_error(res)}")
                    return

                data = res.json()
                tier = data.get("tier", 1)
                provider = data.get("provider", "gemini").lower()
                model_name = data.get("model_name", "gemini-2.5-flash")

                spec = get_provider(provider)
                provider_display = spec.display_name if spec else provider.upper()

                embed = discord.Embed(title="🤖 Current Model Configuration", color=discord.Color.blue())
                embed.add_field(name="Active Channel", value=f"<#{channel_id}>", inline=False)
                embed.add_field(name="Selected Tier", value=f"**Tier {tier}**", inline=True)
                embed.add_field(name="Provider", value=f"**{provider_display}**", inline=True)
                embed.add_field(name="Model", value=f"`{model_name}`", inline=True)

                ep_host = data.get("endpoint_host")
                ep_scope = data.get("endpoint_scope")
                if ep_host:
                    embed.add_field(
                        name="Tier-3 Tunnel",
                        value=f"`{ep_host}` (scope: **{ep_scope or 'channel'}**)",
                        inline=False,
                    )

                if data.get("is_channel_override"):
                    embed.add_field(name="Configuration Scope", value="📌 **Channel-Specific Override**", inline=False)
                    embed.set_footer(text=f"Updated by @{data.get('updated_by', 'Admin')} • Use '/model reset' to restore server default.")
                elif data.get("is_server_default"):
                    embed.add_field(name="Configuration Scope", value="🌐 **Community Server Default**", inline=False)
                    embed.set_footer(text="Inherited from permanent server settings. Use '/model set scope:Channel' to override.")
                else:
                    embed.add_field(name="Configuration Scope", value="⚙️ **System Fallback** (Google Gemini 2.5 Flash)", inline=False)
                    embed.set_footer(text="Use '/model set' or '/model tunnel' to configure a custom model or remote GPU worker.")

                await interaction.followup.send(embed=embed)

        except Exception as e:
            await interaction.followup.send(f"❌ Failed to query backend engine: {e}")

    async def model_name_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        provider_arg = getattr(interaction.namespace, "provider", None)
        if provider_arg:
            models = get_models_for_provider(provider_arg)
        else:
            models = []
            for p in PROVIDERS.values():
                for m in p.models:
                    if m not in models:
                        models.append(m)

        filtered = [
            app_commands.Choice(name=m, value=m)
            for m in models if current.lower() in m.lower()
        ][:25]

        if current and not any(c.value == current for c in filtered) and len(filtered) < 25:
            filtered.insert(0, app_commands.Choice(name=f"Custom: {current}", value=current))

        return filtered

    @model_group.command(name="set", description="Set model tier and provider (per channel or permanent community default)")
    @app_commands.describe(
        tier="Choose Tier: 1 (Cloud Primary), 2 (Local Ollama), 3 (Kaggle T4 / Remote Tunnel)",
        provider="Select Provider: Google AI Studio, DigitalOcean, Anthropic, Qwen, DeepSeek, Ollama, Kaggle",
        scope="Set for this channel only or as the community server default",
        model_name="Optional custom model name (autocomplete available)",
        tunnel_url="Optional HTTPS worker tunnel URL for Tier 3 (e.g. https://xxx.trycloudflare.com)",
    )
    @app_commands.choices(
        tier=[
            app_commands.Choice(name="Tier 1 — Cloud Primary: Google / DigitalOcean / Anthropic / Qwen / DeepSeek", value=1),
            app_commands.Choice(name="Tier 2 — Local VPS: Ollama", value=2),
            app_commands.Choice(name="Tier 3 — Batch GPU: Kaggle / Remote Tunnel", value=3),
        ],
        provider=[
            app_commands.Choice(name="Google AI Studio (Gemini / Gemma)", value="gemini"),
            app_commands.Choice(name="DigitalOcean Gradient", value="digitalocean"),
            app_commands.Choice(name="Anthropic Claude", value="anthropic"),
            app_commands.Choice(name="Alibaba Qwen", value="qwen"),
            app_commands.Choice(name="DeepSeek", value="deepseek"),
            app_commands.Choice(name="Local VPS (Ollama)", value="ollama"),
            app_commands.Choice(name="Batch GPU (Kaggle / Tunnel)", value="kaggle"),
        ],
        scope=[
            app_commands.Choice(name="Channel (This channel only)", value="channel"),
            app_commands.Choice(name="Server (Permanent Community Default)", value="server"),
        ],
    )
    @app_commands.autocomplete(model_name=model_name_autocomplete)
    async def model_set(
        self,
        interaction: discord.Interaction,
        tier: app_commands.Choice[int],
        provider: app_commands.Choice[str],
        scope: app_commands.Choice[str] = None,
        model_name: str = None,
        tunnel_url: str = None,
    ):
        await interaction.response.defer(thinking=True)

        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return

        channel_id = str(interaction.channel_id)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "dm"
        chosen_scope = scope.value if scope else "channel"
        if chosen_scope == "server" and not interaction.guild_id:
            await interaction.followup.send("⚠️ Server scope is only available inside a Discord server.", ephemeral=True)
            return
        if tunnel_url and settings.KAGGLE_API_KEY and not settings.TIER3_ALLOWED_HOSTS:
            if not await self.bot.is_owner(interaction.user):
                await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
                return
        user_name = interaction.user.display_name

        payload = {
            "channel_id": channel_id,
            "guild_id": guild_id,
            "scope": chosen_scope,
            "tier": tier.value,
            "provider": provider.value,
            "model_name": model_name,
            "endpoint_url": tunnel_url,
            "updated_by": user_name,
        }

        try:
            async with api_client(timeout=15.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/model/set", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to update configuration: {format_backend_error(res)}")
                    return

                data = res.json().get("data", {})
                active_model = data.get("model_name", model_name or "default")
                ep_host = data.get("endpoint_host")

                if chosen_scope == "server":
                    embed = discord.Embed(
                        title="🌐 Community Model Default Updated",
                        description=f"The entire server **{interaction.guild.name if interaction.guild else ''}** is now configured to **Tier {tier.value}** via **{provider.name}**.",
                        color=discord.Color.gold(),
                    )
                    embed.add_field(name="Server Default Model", value=f"`{active_model}`", inline=True)
                    embed.add_field(name="Configured By", value=f"@{user_name}", inline=True)
                    if ep_host:
                        embed.add_field(name="Tunnel Host", value=f"`{ep_host}`", inline=False)
                    embed.set_footer(text="All server channels without specific overrides will inherit this model.")
                else:
                    embed = discord.Embed(
                        title="📌 Channel Model Override Set",
                        description=f"Channel <#{channel_id}> is now locked to **Tier {tier.value}** via **{provider.name}**.",
                        color=discord.Color.green(),
                    )
                    embed.add_field(name="Channel Model", value=f"`{active_model}`", inline=True)
                    embed.add_field(name="Configured By", value=f"@{user_name}", inline=True)
                    if ep_host:
                        embed.add_field(name="Tunnel Host", value=f"`{ep_host}`", inline=False)
                    embed.set_footer(text="Use '/model reset' to revert this channel back to community server defaults.")

                if provider.value == "kaggle" and data.get("persisted") is False:
                    embed.add_field(
                        name="⚠️ Persistence Notice",
                        value="Saved in runtime memory only — run migration `007_v4_tier3_endpoints.sql` in Supabase to persist across restarts.",
                        inline=False,
                    )
                await interaction.followup.send(embed=embed)

        except Exception as e:
            await interaction.followup.send(f"❌ Failed to reach backend engine: {e}")

    @model_group.command(name="tunnel", description="Connect a dynamic Tier-3 HTTPS tunnel URL (e.g. Cloudflare) without editing .env")
    @app_commands.describe(
        url="HTTPS base URL of the remote worker (e.g. https://abc-xyz.trycloudflare.com)",
        scope="Apply to this channel only or as the server default",
        model_name="Optional model ID (auto-detected via /v1/models if omitted)",
        activate="Immediately switch this channel/server to Tier 3 (default: true)",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="Channel (This channel only)", value="channel"),
            app_commands.Choice(name="Server (Community Default)", value="server"),
        ]
    )
    async def model_tunnel(
        self,
        interaction: discord.Interaction,
        url: str,
        scope: app_commands.Choice[str] = None,
        model_name: str = None,
        activate: bool = True,
    ):
        await interaction.response.defer(thinking=True)
        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return
        if not interaction.guild_id and not await self.bot.is_owner(interaction.user):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return
        if settings.KAGGLE_API_KEY and not settings.TIER3_ALLOWED_HOSTS:
            if not await self.bot.is_owner(interaction.user):
                await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
                return

        chosen_scope = scope.value if scope else "channel"
        if chosen_scope == "server" and not interaction.guild_id:
            await interaction.followup.send("⚠️ Server scope is only available inside a Discord server.", ephemeral=True)
            return
        payload = {
            "channel_id": str(interaction.channel_id),
            "guild_id": str(interaction.guild_id) if interaction.guild_id else "dm",
            "scope": chosen_scope,
            "endpoint_url": url.strip(),
            "model_name": model_name,
            "activate": activate,
            "updated_by": interaction.user.display_name,
        }
        try:
            async with api_client(timeout=15.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/model/tunnel", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Could not connect tunnel: {format_backend_error(res)}")
                    return

                data = res.json()
                host = data.get("endpoint_host", "?")
                active_model = data.get("model_name", "default")
                latency = data.get("latency_ms", 0)
                persisted = data.get("persisted", True)
                actual_scope = data.get("scope", chosen_scope)
                embed = discord.Embed(
                    title="🔗 Tier-3 Tunnel Connected",
                    description=f"Verified and saved **`{host}`** for **{actual_scope}** scope.",
                    color=discord.Color.green() if persisted else discord.Color.orange(),
                )
                embed.add_field(name="Model", value=f"`{active_model}`", inline=True)
                embed.add_field(name="Latency", value=f"`{latency} ms`", inline=True)
                embed.add_field(name="Active", value="Yes (Tier 3)" if activate else "Saved only", inline=True)
                if data.get("detected_model"):
                    embed.set_footer(text=f"Auto-detected from /v1/models • Updated by @{interaction.user.display_name}")
                else:
                    embed.set_footer(text=f"Updated by @{interaction.user.display_name}")
                if not persisted:
                    embed.add_field(
                        name="⚠️ Persistence Notice",
                        value="Active in memory only — apply migration `007_v4_tier3_endpoints.sql` in Supabase so it survives restarts.",
                        inline=False,
                    )
                await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to configure tunnel: {e}")

    @model_group.command(name="reset", description="Clear channel model override and revert to community server defaults")
    async def model_reset(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)

        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return

        channel_id = str(interaction.channel_id)
        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/model/reset", params={"channel_id": channel_id})
                if res.status_code == 200:
                    embed = discord.Embed(
                        title="🔄 Channel Model Override Cleared",
                        description=f"Channel <#{channel_id}> has been reset and will now **inherit the community server default model**.",
                        color=discord.Color.teal(),
                    )
                    await interaction.followup.send(embed=embed)
                else:
                    await interaction.followup.send(f"⚠️ Failed to reset channel model: {format_backend_error(res)}")
        except Exception as e:
            await interaction.followup.send(f"❌ Error resetting model: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(ModelSlash(bot))
