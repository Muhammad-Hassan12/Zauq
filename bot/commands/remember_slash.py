import discord
from discord import app_commands
from discord.ext import commands
from bot.auth import check_admin_authorization, make_denied_embed
from bot.api import BACKEND_URL, api_client, format_backend_error


class RememberSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="remember", description="Save a server or global lore fact into Zauq vector memory")
    @app_commands.describe(
        fact="The fact, rule, doc note, or inside joke to remember",
        source_type="Category: inside_joke, rule, doc, repo",
        scope="Save for this server only, or globally across all servers & DMs (Admin only)",
    )
    @app_commands.choices(
        source_type=[
            app_commands.Choice(name="Inside Joke", value="inside_joke"),
            app_commands.Choice(name="Server Rule", value="rule"),
            app_commands.Choice(name="Documentation", value="doc"),
            app_commands.Choice(name="Repository Note", value="repo"),
        ],
        scope=[
            app_commands.Choice(name="Server (This server only)", value="server"),
            app_commands.Choice(name="Global (All servers & DMs — Admin only)", value="global"),
        ],
    )
    async def remember(
        self,
        interaction: discord.Interaction,
        fact: str,
        source_type: app_commands.Choice[str] = None,
        scope: app_commands.Choice[str] = None,
    ):
        await interaction.response.defer(thinking=True)
        chosen_scope = scope.value if scope else ("server" if interaction.guild_id else "global")

        if chosen_scope == "global":
            if not await self.bot.is_owner(interaction.user):
                await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
                return
            guild_id = "global"
        else:
            if not interaction.guild_id:
                await interaction.followup.send("⚠️ Server scope is only available inside a Discord server.", ephemeral=True)
                return
            if not await check_admin_authorization(interaction):
                await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
                return
            guild_id = str(interaction.guild_id)

        category = source_type.value if source_type else "inside_joke"
        payload = {
            "guild_id": guild_id,
            "source_type": category,
            "content": fact,
        }

        try:
            async with api_client(timeout=10.0, admin=(guild_id == "global")) as client:
                res = await client.post(f"{BACKEND_URL}/api/lore/add", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to store lore: {format_backend_error(res)}")
                    return

                scope_label = "Global (All Servers & DMs)" if guild_id == "global" else f"Server ({interaction.guild.name if interaction.guild else guild_id})"
                embed = discord.Embed(
                    title="🧠 Lore Remembered",
                    description=f"Saved to vector memory under **[{category.upper()}]** • Scope: **{scope_label}**",
                    color=discord.Color.purple(),
                )
                embed.add_field(name="Fact", value=f"\"{fact[:1000]}\"", inline=False)
                embed.set_footer(text=f"Added by @{interaction.user.name} • Retrieved only when semantically relevant")
                await interaction.followup.send(embed=embed)

        except Exception as e:
            await interaction.followup.send(f"❌ Error communicating with Zauq engine: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(RememberSlash(bot))
