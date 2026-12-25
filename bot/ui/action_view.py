"""Discord UI components for Human-in-the-Loop side-effect approval."""

import logging
import json
import io
import discord
from typing import Any, Optional
from bot.api import BACKEND_URL, api_client, format_backend_error

logger = logging.getLogger("zauq.bot.ui.action_view")

_MAX_FIELD_JSON_CHARS = 960


def _safe_code_block_text(text: str, limit: int = _MAX_FIELD_JSON_CHARS) -> str:
    cleaned = text.replace("```", "` ` `")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "\n...[truncated]"
    return cleaned


class ActionConfirmationView(discord.ui.View):
    """Interactive Discord buttons for approving or denying staged side-effect actions."""

    def __init__(
        self,
        action_id: str,
        initiator_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        risk: str = "write",
        timeout: float = 300.0,
        signature: Optional[str] = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.action_id = action_id
        self.initiator_id = str(initiator_id)
        self.tool_name = tool_name
        self.arguments = arguments
        self.risk = risk
        self.signature = signature
        self.message: Optional[discord.Message] = None
        self._acting = False

    def build_preview_embed(self) -> discord.Embed:
        """Construct a formatted Discord embed previewing the proposed action."""
        embed = discord.Embed(
            title="⚠️ Action Requires Confirmation",
            description=(
                f"Zauq wants to execute a side-effect tool (**{self.risk.upper()}** risk).\n"
                "Please review the parameters below and confirm execution."
            ),
            color=0xf39c12 if self.risk == "write" else 0xe74c3c,
        )
        embed.add_field(name="Tool", value=f"`{self.tool_name}`", inline=True)
        embed.add_field(name="Risk Level", value=f"`{self.risk.upper()}`", inline=True)
        embed.add_field(name="Initiated By", value=f"<@{self.initiator_id}>", inline=True)

        from backend.security.sanitizer import sanitize_object
        raw_args_str = json.dumps(sanitize_object(self.arguments), indent=2)
        if len(raw_args_str) > _MAX_FIELD_JSON_CHARS:
            embed.description += "\nUse **Review arguments** to download the complete payload before approving."
        args_str = _safe_code_block_text(raw_args_str, _MAX_FIELD_JSON_CHARS)
        embed.add_field(
            name="Proposed Arguments",
            value=f"```json\n{args_str}\n```",
            inline=False,
        )
        embed.set_footer(text=f"Action ID: {self.action_id} • Expires in 5 minutes")
        return embed

    @discord.ui.button(label="Review arguments", style=discord.ButtonStyle.secondary)
    async def review_arguments(self, interaction: discord.Interaction, button: discord.ui.Button):
        from backend.security.sanitizer import sanitize_object
        data = json.dumps(sanitize_object(self.arguments), indent=2, ensure_ascii=False).encode("utf-8")
        await interaction.response.send_message(
            file=discord.File(io.BytesIO(data), filename="proposed-action.json"),
            ephemeral=True,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Enforce that only the initiating user or server administrator can act."""
        is_initiator = str(interaction.user.id) == self.initiator_id
        is_admin = False
        if interaction.guild and hasattr(interaction.user, "guild_permissions"):
            is_admin = bool(interaction.user.guild_permissions.administrator)

        if not (is_initiator or is_admin):
            await interaction.response.send_message(
                "⛔ You cannot approve or deny this action. Only the initiating user or an administrator can confirm.",
                ephemeral=True,
            )
            return False
        return True

    def _set_buttons_disabled(self, disabled: bool) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = disabled

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success, emoji="✅")
    async def approve_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self._acting:
            await interaction.response.send_message("⏳ Action is already being processed.", ephemeral=True)
            return
        self._acting = True
        self._set_buttons_disabled(True)
        await interaction.response.defer()
        is_admin = False
        if interaction.guild and hasattr(interaction.user, "guild_permissions"):
            is_admin = bool(interaction.user.guild_permissions.administrator)

        try:
            async with api_client(timeout=35.0, admin=is_admin, user_id=str(interaction.user.id)) as client:
                res = await client.post(
                    f"{BACKEND_URL}/api/actions/{self.action_id}/approve",
                    json={
                        "user_id": str(interaction.user.id),
                        "is_admin": is_admin,
                        "signature": self.signature,
                    },
                )

            if res.status_code == 200:
                data = res.json()
                exec_data = data.get("execution", {})
                success = exec_data.get("success", False)

                embed = discord.Embed(
                    title="✅ Action Approved & Executed" if success else "⚠️ Action Approved but Failed",
                    color=0x2ecc71 if success else 0xe67e22,
                )
                embed.description = f"Approved by <@{interaction.user.id}>."
                embed.add_field(name="Tool", value=f"`{self.tool_name}`", inline=True)

                output_text = _safe_code_block_text(
                    str(exec_data.get("content") or exec_data.get("error") or "Done."),
                    _MAX_FIELD_JSON_CHARS,
                )
                embed.add_field(
                    name="Result",
                    value=f"```\n{output_text}\n```",
                    inline=False,
                )
                await interaction.edit_original_response(embed=embed, view=self)
            elif res.status_code in (429, 500, 502, 503, 504):
                self._acting = False
                self._set_buttons_disabled(False)
                err_detail = format_backend_error(res)
                await interaction.followup.send(
                    f"⚠️ Temporary backend error ({res.status_code}): `{err_detail}`. You may retry.",
                    ephemeral=True,
                )
            else:
                err_detail = format_backend_error(res)
                embed = discord.Embed(
                    title="❌ Approval Rejected by Policy",
                    description=f"Backend rejected execution: `{err_detail}`",
                    color=0xe74c3c,
                )
                await interaction.edit_original_response(embed=embed, view=self)

        except Exception as e:
            self._acting = False
            self._set_buttons_disabled(False)
            logger.error(f"Error approving action '{self.action_id}': {e}")
            await interaction.followup.send("❌ Error communicating with backend.", ephemeral=True)

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger, emoji="❌")
    async def deny_button(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self._acting:
            await interaction.response.send_message("⏳ Action is already being processed.", ephemeral=True)
            return
        self._acting = True
        self._set_buttons_disabled(True)
        await interaction.response.defer()
        is_admin = False
        if interaction.guild and hasattr(interaction.user, "guild_permissions"):
            is_admin = bool(interaction.user.guild_permissions.administrator)

        try:
            async with api_client(timeout=10.0, admin=is_admin, user_id=str(interaction.user.id)) as client:
                res = await client.post(
                    f"{BACKEND_URL}/api/actions/{self.action_id}/deny",
                    json={
                        "user_id": str(interaction.user.id),
                        "is_admin": is_admin,
                    },
                )

            if res.status_code != 200:
                self._acting = False
                self._set_buttons_disabled(False)
                await interaction.followup.send(
                    "The backend rejected this denial. Check the action status before trying again.",
                    ephemeral=True,
                )
                return

            embed = discord.Embed(
                title="❌ Action Denied",
                description=f"Action `{self.tool_name}` was denied by <@{interaction.user.id}>. Execution cancelled.",
                color=0x7f8c8d,
            )
            await interaction.edit_original_response(embed=embed, view=self)

        except Exception as e:
            self._acting = False
            self._set_buttons_disabled(False)
            logger.error(f"Error denying action '{self.action_id}': {e}")
            await interaction.followup.send("❌ Error communicating with backend.", ephemeral=True)

    async def on_timeout(self) -> None:
        """Automatically disable buttons when the action expires."""
        self._set_buttons_disabled(True)

        if self.message:
            try:
                embed = discord.Embed(
                    title="⏱️ Action Expired",
                    description=f"Action `{self.tool_name}` was not approved within the time limit. Execution cancelled.",
                    color=0x7f8c8d,
                )
                await self.message.edit(embed=embed, view=self)
            except Exception:
                pass
