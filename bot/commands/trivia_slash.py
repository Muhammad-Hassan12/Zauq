import httpx
import discord
from discord import app_commands
from discord.ext import commands
from backend.config import settings
from bot.api import BACKEND_URL, api_client, format_backend_error

class TriviaView(discord.ui.View):
    def __init__(self, correct_index: int, explanation: str, author_id: int, guild_id: str):
        super().__init__(timeout=60.0)
        self.correct_index = correct_index
        self.explanation = explanation
        self.author_id = author_id
        self.guild_id = guild_id
        self.message = None

    async def on_timeout(self):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass

    async def _handle_answer(self, interaction: discord.Interaction, chosen_index: int):
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

        user_id = str(interaction.user.id)

        if chosen_index == self.correct_index:
            xp_amount = 5
            stat_type = "trivia_correct"
            embed = discord.Embed(
                title="🎉 Correct Answer! (+5 XP)",
                description=f"**Congratulations @{interaction.user.name}!**\n\n💡 **Explanation:** {self.explanation}",
                color=discord.Color.green()
            )
        else:
            xp_amount = 1
            stat_type = "trivia_played"
            options_labels = ["A", "B", "C", "D"]
            correct_letter = options_labels[self.correct_index] if self.correct_index < len(options_labels) else str(self.correct_index + 1)
            embed = discord.Embed(
                title="❌ Incorrect! (+1 XP for trying)",
                description=f"Sorry @{interaction.user.name}, the correct answer was **Option {correct_letter}**.\n\n💡 **Explanation:** {self.explanation}",
                color=discord.Color.red()
            )

        await interaction.response.edit_message(embed=embed, view=self)
        self.stop()

        try:
            async with api_client(timeout=5.0) as client:
                await client.post(
                    f"{BACKEND_URL}/api/xp/award",
                    params={
                        "user_id": user_id,
                        "guild_id": self.guild_id,
                        "display_name": interaction.user.display_name,
                        "xp": xp_amount,
                        "stat_type": stat_type,
                    },
                )
        except Exception:
            pass

    @discord.ui.button(label="Option A", style=discord.ButtonStyle.primary, custom_id="btn_a")
    async def button_a(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_answer(interaction, 0)

    @discord.ui.button(label="Option B", style=discord.ButtonStyle.primary, custom_id="btn_b")
    async def button_b(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_answer(interaction, 1)

    @discord.ui.button(label="Option C", style=discord.ButtonStyle.primary, custom_id="btn_c")
    async def button_c(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_answer(interaction, 2)

    @discord.ui.button(label="Option D", style=discord.ButtonStyle.primary, custom_id="btn_d")
    async def button_d(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._handle_answer(interaction, 3)

class TriviaSlash(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(name="trivia", description="Start an interactive tech & server-lore trivia question")
    @app_commands.describe(difficulty="Question difficulty: easy, medium, hard")
    @app_commands.choices(
        difficulty=[
            app_commands.Choice(name="Easy", value="easy"),
            app_commands.Choice(name="Medium", value="medium"),
            app_commands.Choice(name="Hard", value="hard"),
        ]
    )
    async def start_trivia(self, interaction: discord.Interaction, difficulty: app_commands.Choice[str] = None):
        await interaction.response.defer(thinking=True)
        guild_id = str(interaction.guild_id) if interaction.guild_id else "dm"
        diff_val = difficulty.value if difficulty else "medium"

        try:
            async with api_client(timeout=10.0) as client:
                res = await client.get(
                    f"{BACKEND_URL}/api/games/trivia",
                    params={"guild_id": guild_id, "difficulty": diff_val},
                )
                if res.status_code != 200:
                    await interaction.followup.send(f"⚠️ Trivia Error: {format_backend_error(res)}")
                    return

                data = res.json()
                question = data.get("question", "Sample Question?")
                options = data.get("options", [])
                correct_index = data.get("correct_index", 0)
                explanation = data.get("explanation", "No explanation available.")

                embed = discord.Embed(
                    title=f"🎮 Zauq Trivia Time! ({diff_val.capitalize()})",
                    description=f"**{question}**\n\n" + "\n".join([f"**{chr(65+i)}.** {opt}" for i, opt in enumerate(options)]),
                    color=discord.Color.gold()
                )
                embed.set_footer(text="Click a button below to answer within 60s! Correct answers win +5 XP.")

                view = TriviaView(correct_index=correct_index, explanation=explanation, author_id=interaction.user.id, guild_id=guild_id)
                view.message = await interaction.followup.send(embed=embed, view=view, wait=True)

        except Exception as e:
            await interaction.followup.send(f"❌ Error initiating trivia: {e}")

async def setup(bot: commands.Bot):
    await bot.add_cog(TriviaSlash(bot))
