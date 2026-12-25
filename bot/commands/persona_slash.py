import discord
from discord import app_commands
from discord.ext import commands
from bot.auth import check_admin_authorization, make_denied_embed
from bot.api import BACKEND_URL, api_client, format_backend_error

PERSONA_PRESETS = {
    "company_dev": (
        "You are Zauq, a senior engineering assistant supporting this team's software repositories, "
        "architecture decisions, code reviews, and debugging workflows. Be direct, technical, and precise."
    ),
    "study_tutor": (
        "You are Zauq, a patient, Socratic study tutor. Break down concepts step by step with clear examples, "
        "check understanding gently, and encourage critical thinking rather than giving bare answers."
    ),
    "strict_concise": (
        "You are Zauq, an ultra-concise technical assistant. Answer directly in the fewest words or lines "
        "needed for accuracy. Skip greetings, filler, and unnecessary caveats."
    ),
    "bilingual_hangout": (
        "You are Zauq, a witty, casual, bilingual Discord companion fluent in English and Roman Urdu. "
        "Keep banter fun and sharp while staying genuinely helpful when real questions come up."
    ),
}


class PersonaSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    persona_group = app_commands.Group(name="persona", description="Customize Zauq's system persona for this channel")

    @persona_group.command(name="set", description="Set a custom system persona prompt for this channel")
    @app_commands.describe(prompt="Custom instructions describing Zauq's role and tone in this channel (max 3000 chars)")
    async def persona_set(self, interaction: discord.Interaction, prompt: str):
        await interaction.response.defer(thinking=True)
        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return

        payload = {
            "channel_id": str(interaction.channel_id),
            "guild_id": str(interaction.guild_id) if interaction.guild_id else "dm",
            "prompt": prompt,
        }
        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/chat/persona", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Could not update persona: {format_backend_error(res)}")
                    return
                embed = discord.Embed(
                    title="🎭 Channel Persona Updated",
                    description=f"Custom persona saved for <#{interaction.channel_id}>:\n\n> {prompt[:900]}",
                    color=discord.Color.green(),
                )
                embed.set_footer(text="Security & prompt-injection policies stay active. Use /persona reset to revert.")
                await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ Error updating persona: {e}")

    @persona_group.command(name="preset", description="Apply a built-in persona preset to this channel")
    @app_commands.choices(
        preset=[
            app_commands.Choice(name="Company Dev (Engineering team assistant)", value="company_dev"),
            app_commands.Choice(name="Study Tutor (Step-by-step teacher)", value="study_tutor"),
            app_commands.Choice(name="Strict Concise (Minimal filler)", value="strict_concise"),
            app_commands.Choice(name="Bilingual Hangout (English + Roman Urdu)", value="bilingual_hangout"),
        ]
    )
    async def persona_preset(self, interaction: discord.Interaction, preset: app_commands.Choice[str]):
        await interaction.response.defer(thinking=True)
        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return
        prompt = PERSONA_PRESETS.get(preset.value)
        if not prompt:
            await interaction.followup.send("⚠️ Unknown preset.", ephemeral=True)
            return
        payload = {
            "channel_id": str(interaction.channel_id),
            "guild_id": str(interaction.guild_id) if interaction.guild_id else "dm",
            "prompt": prompt,
        }
        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/chat/persona", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Could not apply preset: {format_backend_error(res)}")
                    return
                embed = discord.Embed(
                    title="🎭 Persona Preset Applied",
                    description=f"Channel <#{interaction.channel_id}> is now using **{preset.name}**.\n\n> {prompt}",
                    color=discord.Color.teal(),
                )
                embed.set_footer(text="Use /persona reset to revert to the default Dev/Hangout mode persona.")
                await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ Error applying preset: {e}")

    @persona_group.command(name="view", description="Show the active persona configuration for this channel")
    async def persona_view(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            async with api_client(timeout=10.0) as client:
                res = await client.get(
                    f"{BACKEND_URL}/api/chat/persona",
                    params={
                        "channel_id": str(interaction.channel_id),
                        "guild_id": str(interaction.guild_id) if interaction.guild_id else "dm",
                    },
                )
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to fetch persona: {format_backend_error(res)}", ephemeral=True)
                    return
                d = res.json()
                custom = d.get("custom_persona")
                mode = d.get("mode", "hangout")
                embed = discord.Embed(
                    title="🎭 Active Channel Persona",
                    description=(
                        f"**Custom Override:**\n> {custom[:1500]}"
                        if custom
                        else f"Using the default neutral **{mode.title()} Mode** persona."
                    ),
                    color=discord.Color.blue(),
                )
                await interaction.followup.send(embed=embed, ephemeral=True)
        except Exception as e:
            await interaction.followup.send(f"❌ Error fetching persona: {e}", ephemeral=True)

    @persona_group.command(name="reset", description="Clear the custom persona and revert to the default mode persona")
    async def persona_reset(self, interaction: discord.Interaction):
        await interaction.response.defer(thinking=True)
        if not await check_admin_authorization(interaction):
            await interaction.followup.send(embed=make_denied_embed(), ephemeral=True)
            return
        payload = {
            "channel_id": str(interaction.channel_id),
            "guild_id": str(interaction.guild_id) if interaction.guild_id else "dm",
            "prompt": None,
        }
        try:
            async with api_client(timeout=10.0, admin=True) as client:
                res = await client.post(f"{BACKEND_URL}/api/chat/persona", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Failed to reset persona: {format_backend_error(res)}")
                    return
                embed = discord.Embed(
                    title="🔄 Channel Persona Reset",
                    description=f"Custom persona cleared for <#{interaction.channel_id}>. Reverting to the default mode persona.",
                    color=discord.Color.teal(),
                )
                await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"❌ Error resetting persona: {e}")


async def setup(bot: commands.Bot):
    await bot.add_cog(PersonaSlash(bot))
