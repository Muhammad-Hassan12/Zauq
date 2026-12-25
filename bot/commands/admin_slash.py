import httpx
import discord
from discord import app_commands
from discord.ext import commands
from backend.config import settings
from bot.api import BACKEND_URL, api_client, format_backend_error

class AdminSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    admin_group = app_commands.Group(name="admin", description="Admin dashboard and server diagnostic tools")

    @admin_group.command(name="memory", description="View server memory and lore vector stats")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def memory_stats(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "global"

        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.get(f"{BACKEND_URL}/api/admin/memory_stats", params={"guild_id": guild_id})
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Error fetching memory stats: {format_backend_error(res)}", ephemeral=True)
                    return

                data = res.json()
                embed = discord.Embed(
                    title="🧠 Zauq Vector Memory Stats",
                    color=discord.Color.purple()
                )
                embed.add_field(name="User Memories", value=f"**{data.get('user_memories', 0)}**", inline=True)
                embed.add_field(name="Server Lore Entries", value=f"**{data.get('server_lore', 0)}**", inline=True)
                embed.add_field(name="Data Source", value=f"`{data.get('source', 'backend').upper()}`", inline=True)

                metrics_res = await client.get(f"{BACKEND_URL}/api/admin/metrics", params={"guild_id": guild_id})
                if metrics_res.status_code == 200:
                    metrics = metrics_res.json()
                    embed.add_field(name="Total API Requests", value=f"**{metrics.get('total_requests', 0)}**", inline=True)
                    embed.add_field(name="Avg Response Latency", value=f"**{metrics.get('avg_latency_ms', 0)} ms**", inline=True)

                await interaction.followup.send(embed=embed, ephemeral=True)

        except Exception as e:
            await interaction.followup.send(f"❌ Error querying admin metrics: {e}", ephemeral=True)

    @admin_group.command(name="channels", description="View channels with configured AI profiles")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def active_channels(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "global"

        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.get(f"{BACKEND_URL}/api/admin/active_channels", params={"guild_id": guild_id})
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Error fetching channels: {format_backend_error(res)}", ephemeral=True)
                    return

                data = res.json()
                channels = data.get("channels", [])

                if not channels:
                    await interaction.followup.send("📭 No channels have been configured with AI profiles yet.", ephemeral=True)
                    return

                embed = discord.Embed(
                    title="📡 Active AI Channel Profiles",
                    description=f"**{len(channels)}** channel(s) configured in this server",
                    color=discord.Color.teal()
                )

                for ch in channels[:15]:  # Cap at 15 to avoid embed limits
                    ch_id = ch.get("channel_id", "?")
                    mode = ch.get("operating_mode", "hangout")
                    temp = ch.get("temperature", "default")
                    embed.add_field(
                        name=f"<#{ch_id}>",
                        value=f"Mode: `{mode}` | Temp: `{temp}`",
                        inline=True
                    )

                await interaction.followup.send(embed=embed, ephemeral=True)

        except Exception as e:
            await interaction.followup.send(f"❌ Error querying active channels: {e}", ephemeral=True)

    @admin_group.command(name="set_role", description="Designate an upper role with management permissions for Zauq")
    @app_commands.guild_only()
    @app_commands.describe(role="Discord role to grant management permissions (leave empty to clear)")
    @app_commands.checks.has_permissions(administrator=True)
    async def set_admin_role(self, interaction: discord.Interaction, role: discord.Role = None):
        await interaction.response.defer(thinking=True, ephemeral=True)
        if not interaction.guild:
            await interaction.followup.send("⚠️ This command can only be used within a server.", ephemeral=True)
            return

        guild_id = str(interaction.guild.id)
        role_id = str(role.id) if role else None
        role_name = role.name if role else "None"

        try:
            async with api_client(timeout=10.0, admin=True) as client:
                payload = {"guild_id": guild_id, "role_id": role_id}
                res = await client.post(f"{BACKEND_URL}/api/admin/set_role", json=payload)
                if res.status_code == 200:
                    if role:
                        embed = discord.Embed(
                            title="🛡️ Admin Role Configured",
                            description=f"Members with the role <@&{role_id}> (**{role_name}**) are now authorized to configure Zauq models, modes, and settings.",
                            color=discord.Color.green()
                        )
                    else:
                        embed = discord.Embed(
                            title="🛡️ Admin Role Cleared",
                            description="Custom admin role has been cleared. Only members with standard Discord **Administrator** permissions can configure Zauq.",
                            color=discord.Color.gold()
                        )
                    await interaction.followup.send(embed=embed, ephemeral=True)
                else:
                    await interaction.followup.send(f"⚠️ Failed to update admin role: {format_backend_error(res)}", ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error setting admin role: {e}", ephemeral=True)

    @admin_group.command(name="health", description="Inspect live provider, search quota, Supabase migration, sandbox, and tunnel health")
    @app_commands.checks.has_permissions(administrator=True)
    async def admin_health(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        channel_id = str(interaction.channel_id)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "dm"
        try:
            async with api_client(timeout=15.0, admin=True) as client:
                res = await client.get(
                    f"{BACKEND_URL}/api/admin/health",
                    params={"channel_id": channel_id, "guild_id": guild_id},
                )
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Health check failed ({res.status_code}): {format_backend_error(res)}", ephemeral=True)
                    return
                d = res.json()
                provs = d.get("providers_configured", {})
                prov_lines = ", ".join(f"{'🟢' if ok else '⚪'} `{p}`" for p, ok in provs.items())

                srch = d.get("search", {})
                q = srch.get("serper_quota", {})
                quota_txt = (
                    f"{q.get('used', 0)}/{q.get('daily_limit', 0)} (auto cap {q.get('auto_limit', 0)})"
                    if q.get("daily_limit")
                    else "Unlimited"
                )
                db = d.get("database", {})
                pending = db.get("pending_migrations", [])
                db_val = (
                    ("🟢 Connected" if db.get("connected") else "🔴 Disconnected")
                    + ("\n⚠️ Pending: " + ", ".join(f"`{m}`" for m in pending) if pending else "\n✅ Schema up to date")
                )

                sb = d.get("sandbox", {})
                sb_val = f"Docker: {'🟢' if sb.get('docker_available') else '🔴'} • Isolated: `{'Yes' if sb.get('isolated_runner') else 'No'}`"
                mcp = d.get("mcp", {})
                mcp_val = f"Enabled: `{mcp.get('master_enabled')}` • Connected: `{mcp.get('servers_connected')}/{mcp.get('servers_total')}`"
                t3 = d.get("tier3", {})
                if t3.get("configured"):
                    t3_val = f"`{t3.get('host')}` ({t3.get('scope')}) • {'🟢 Online' if t3.get('online') else '🔴 Offline'}"
                else:
                    t3_val = "⚪ Not configured"

                embed = discord.Embed(
                    title="🩺 Zauq Operator Health Diagnostics",
                    color=discord.Color.orange() if pending else discord.Color.green(),
                )
                embed.add_field(name="Providers", value=prov_lines or "None", inline=False)
                embed.add_field(
                    name="Search & Quota",
                    value=(
                        f"Mode: `{srch.get('auto_search_mode')}` • Serper: {'🟢' if srch.get('serper_configured') else '⚪'} • "
                        f"arXiv: {'🟢' if srch.get('native_arxiv_enabled') else '⚪'}\nQuota (UTC): `{quota_txt}`"
                    ),
                    inline=False,
                )
                embed.add_field(name="Database & Migrations", value=db_val, inline=False)
                embed.add_field(name="Sandbox", value=sb_val, inline=True)
                embed.add_field(name="MCP", value=mcp_val, inline=True)
                embed.add_field(name="Tier-3 Tunnel", value=t3_val, inline=False)
                embed.set_footer(text=f"Auxiliary model: {d.get('auxiliary_model', 'default')}")
                await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error running health diagnostics: {e}", ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(AdminSlash(bot))
