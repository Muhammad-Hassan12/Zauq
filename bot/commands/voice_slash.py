
import io
import httpx
import discord
from discord import app_commands
from discord.ext import commands
from backend.config import settings
from bot.api import BACKEND_URL, api_client, format_backend_error


class VoiceSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    voice_group = app_commands.Group(name="voice", description="Voice channel and TTS voice companion controls")

    @voice_group.command(name="join", description="Join your current voice channel")
    @app_commands.guild_only()
    async def join_channel(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message("⚠️ You are not in a voice channel!", ephemeral=True)
            return

        channel = interaction.user.voice.channel
        await interaction.response.defer(thinking=True)
        try:
            vc = interaction.guild.voice_client if interaction.guild else None
            if vc:
                if vc.channel and vc.channel.id != channel.id and not interaction.user.guild_permissions.move_members:
                    await interaction.followup.send("⚠️ You need `Move Members` permission to move me from another voice channel.", ephemeral=True)
                    return
                await vc.move_to(channel)
            else:
                await channel.connect()
            await interaction.followup.send(f"🔊 Joined voice channel **#{channel.name}**")
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to join voice channel: {e}", ephemeral=True)

    @voice_group.command(name="leave", description="Disconnect from the voice channel")
    @app_commands.guild_only()
    async def leave_channel(self, interaction: discord.Interaction):
        vc = interaction.guild.voice_client if interaction.guild else None
        if not vc:
            await interaction.response.send_message("⚠️ Bot is not in a voice channel.", ephemeral=True)
            return
        user_vc = interaction.user.voice.channel if interaction.user.voice else None
        same_channel = bool(user_vc and vc.channel and user_vc.id == vc.channel.id)
        if not same_channel and not interaction.user.guild_permissions.move_members:
            await interaction.response.send_message("⚠️ Join the same voice channel (or have `Move Members` permission) to disconnect me.", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        try:
            await vc.disconnect()
            await interaction.followup.send("👋 Disconnected from voice channel.")
        except Exception as e:
            await interaction.followup.send(f"❌ Failed to disconnect from voice channel: {e}", ephemeral=True)

    @app_commands.command(name="tts", description="Generate high quality neural voice speech using Edge-TTS")
    @app_commands.describe(
        text="Text message to convert to voice",
        voice="Voice preset: christopher, ava, guy, sonia, brian"
    )
    @app_commands.choices(
        voice=[
            app_commands.Choice(name="Christopher (US Male)", value="christopher"),
            app_commands.Choice(name="Ava (US Female)", value="ava"),
            app_commands.Choice(name="Asad (Urdu Male)", value="asad"),
            app_commands.Choice(name="Uzma (Urdu Female)", value="uzma"),
            app_commands.Choice(name="Madhur (Hindi Male)", value="madhur"),
            app_commands.Choice(name="Hamed (Arabic Male)", value="hamed"),
            app_commands.Choice(name="Alvaro (Spanish Male)", value="alvaro"),
            app_commands.Choice(name="Henri (French Male)", value="henri"),
            app_commands.Choice(name="Keita (Japanese Male)", value="keita"),
        ]
    )
    async def speak_tts(
        self,
        interaction: discord.Interaction,
        text: str,
        voice: app_commands.Choice[str] = None
    ):
        await interaction.response.defer(thinking=True)
        selected_voice = voice.value if voice else "christopher"

        payload = {
            "text": text,
            "voice": selected_voice
        }

        try:
            async with api_client(timeout=15.0) as client:
                res = await client.post(f"{BACKEND_URL}/api/media/tts", json=payload)
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ TTS synthesis error: {format_backend_error(res)}")
                    return

                discord_file = discord.File(io.BytesIO(res.content), filename="zauq_speech.mp3")
                await interaction.followup.send(
                    content=f"🔊 **TTS Speech** (`{selected_voice}`): \"{text[:100]}\"",
                    file=discord_file,
                    allowed_mentions=discord.AllowedMentions.none(),
                )

        except Exception as e:
            await interaction.followup.send(f"❌ Error generating TTS: {e}")

async def setup(bot: commands.Bot):
    await bot.add_cog(VoiceSlash(bot))
