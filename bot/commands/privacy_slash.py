import re
import urllib.parse
import discord
from discord import app_commands
from discord.ext import commands
from bot.api import BACKEND_URL, api_client, format_backend_error


class PrivacySlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    memory_group = app_commands.Group(name="memory", description="Inspect or delete individual episodic memories")

    @memory_group.command(name="list", description="List stored episodic memories associated with your User ID")
    async def list_memories(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        user_id = str(interaction.user.id)
        try:
            async with api_client(timeout=10.0) as client:
                res = await client.get(f"{BACKEND_URL}/api/memory/list", params={"user_id": user_id, "limit": 15})
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to fetch memories: {format_backend_error(res)}", ephemeral=True)
                    return
                memories = res.json().get("memories", [])
                if not memories:
                    await interaction.followup.send("📭 No episodic memories are currently stored for your User ID.", ephemeral=True)
                    return
                lines = []
                for idx, m in enumerate(memories[:15], start=1):
                    mid = str(m.get("memory_id", ""))[:8] or "?"
                    cat = str(m.get("category", "general")).upper()
                    fact = str(m.get("fact_content", ""))[:140]
                    lines.append(f"**{idx}.** `{mid}` `[{cat}]` — {fact}")
                embed = discord.Embed(
                    title="🧠 Your Stored Episodic Memories",
                    description="\n".join(lines)[:4000],
                    color=discord.Color.purple(),
                )
                embed.set_footer(text="Use /memory delete id:<prefix> to remove one, or /forget to delete all.")
                await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error fetching memories: {e}", ephemeral=True)

    @memory_group.command(name="delete", description="Delete a single episodic memory by ID or 8-char prefix")
    @app_commands.describe(id="The memory ID or prefix shown in /memory list")
    async def delete_memory(self, interaction: discord.Interaction, id: str):
        await interaction.response.defer(thinking=True, ephemeral=True)
        clean_id = id.strip()
        if not re.fullmatch(r"[0-9a-fA-F-]{6,36}", clean_id):
            await interaction.followup.send("⚠️ Invalid memory ID format. Use the hex ID or prefix shown in `/memory list`.", ephemeral=True)
            return
        user_id = str(interaction.user.id)
        try:
            encoded_id = urllib.parse.quote(clean_id, safe="")
            async with api_client(timeout=10.0) as client:
                res = await client.delete(
                    f"{BACKEND_URL}/api/memory/{encoded_id}",
                    params={"user_id": user_id},
                )
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Could not delete memory: {format_backend_error(res)}", ephemeral=True)
                    return
                deleted_id = res.json().get("deleted_memory_id", clean_id)
                embed = discord.Embed(
                    title="🗑️ Memory Deleted",
                    description=f"Removed memory `{deleted_id}` from your episodic store.",
                    color=discord.Color.green(),
                )
                await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error deleting memory: {e}", ephemeral=True)

    @app_commands.command(name="forget", description="Purge all stored episodic memories associated with your User ID")
    async def purge_my_data(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        user_id = str(interaction.user.id)

        try:
            async with api_client(timeout=10.0) as client:
                res = await client.delete(f"{BACKEND_URL}/api/memory/purge", params={"user_id": user_id})
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to purge data: {format_backend_error(res)}", ephemeral=True)
                    return

                data = res.json()
                count = data.get("deleted_memories_count", 0)

                embed = discord.Embed(
                    title="🧹 Privacy Data Purge Complete",
                    description=f"Successfully purged **{count}** stored episodic memory entries associated with your User ID (`{user_id}`).",
                    color=discord.Color.green(),
                )
                embed.set_footer(text="Zauq respects user privacy and data retention rights.")
                await interaction.followup.send(embed=embed, ephemeral=True)

        except Exception as e:
            await interaction.followup.send(f"❌ Error purging user data: {e}", ephemeral=True)

    @app_commands.command(name="privacy", description="View Zauq privacy disclosure and data handling policies")
    async def privacy_info(self, interaction: discord.Interaction):
        embed = discord.Embed(
            title="🔒 Zauq Privacy & Data Handling Policy",
            description=(
                "**External processing:**\n"
                "Messages, relevant context and attachments may reach the selected AI provider, fallback providers, search/page services or configured MCP tools. "
                "Provider retention and training terms depend on the operator's accounts; Zauq cannot guarantee their policies.\n\n"
                "**Data Controls:**\n"
                "• `/memory list` and `/memory delete` let you inspect and delete individual episodic facts.\n"
                "• `/forget` deletes all stored episodic facts for your user ID. It does not delete Discord history, logs, lore or provider copies. New conversations may create new memories.\n"
                "• `/model status` shows which AI provider is serving your channel."
            ),
            color=discord.Color.blue(),
        )
        embed.set_footer(text="Zauq — Privacy First AI Architecture")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(PrivacySlash(bot))
