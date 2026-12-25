"""Regression tests for Discord bot auth, UI truncation, stream chunking, code extraction, and /memory validation."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from bot.auth import check_admin_authorization
from bot.commands import privacy_slash
from bot.commands.exec_slash import extract_code_and_lang
from bot.stream_buffer import split_message_chunks
from bot.ui.action_view import ActionConfirmationView


@pytest.mark.asyncio
async def test_dm_check_admin_authorization_requires_is_owner():
    bot_client = MagicMock()
    bot_client.is_owner = AsyncMock(return_value=False)
    interaction = SimpleNamespace(guild=None, guild_id=None, user=SimpleNamespace(id=123), client=bot_client)
    assert await check_admin_authorization(interaction) is False
    bot_client.is_owner.assert_awaited_once_with(interaction.user)

    bot_client.is_owner = AsyncMock(return_value=True)
    assert await check_admin_authorization(interaction) is True


def test_action_confirmation_view_preview_embed_respects_1024_char_limit():
    huge_args = {"payload": "x" * 5000, "nested": "```break```" * 200}
    view = ActionConfirmationView(
        action_id="00000000-0000-0000-0000-000000000010",
        initiator_id="123",
        tool_name="sample.write",
        arguments=huge_args,
        risk="write",
        signature="a" * 64,
    )
    embed = view.build_preview_embed()
    for field in embed.fields:
        assert len(field.value) <= 1024


def test_split_message_chunks_enforces_max_length_with_huge_lines_and_fences():
    long_line = "a" * 4500
    fenced = "```python\n" + ("print('hello world')\n" * 250) + "```"
    combined = f"{long_line}\n\n{fenced}"
    chunks = split_message_chunks(combined, max_length=1900)
    assert chunks
    for ch in chunks:
        assert len(ch) <= 1900


def test_extract_code_and_lang_migrated_from_legacy_suite():
    py_msg = (
        "Here is the solution:\n"
        "```python\n"
        "def fib(n):\n"
        "    return n if n <= 1 else fib(n-1) + fib(n-2)\n"
        "print([fib(i) for i in range(7)])\n"
        "```\nHope this helps!"
    )
    py_code, py_lang = extract_code_and_lang(py_msg)
    assert py_lang == "python"
    assert "def fib" in py_code and "print([fib" in py_code

    js_code, js_lang = extract_code_and_lang("```javascript\nconst arr = [1, 2];\nconsole.log(arr.map(x => x * 10));\n```")
    assert js_lang == "javascript"
    assert "map" in js_code

    sh_code, sh_lang = extract_code_and_lang("```bash\necho hi\n```")
    assert sh_lang == "bash"
    assert "echo hi" in sh_code

    plain_code, plain_lang = extract_code_and_lang("print(42)")
    assert plain_lang == "python"
    assert plain_code == "print(42)"


@pytest.mark.asyncio
async def test_memory_delete_rejects_path_traversal_before_calling_backend(monkeypatch):
    api_mock = MagicMock()
    monkeypatch.setattr(privacy_slash, "api_client", api_mock)
    interaction = MagicMock()
    interaction.user.id = 42
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()

    cog = privacy_slash.PrivacySlash(MagicMock())
    await cog.delete_memory.callback(cog, interaction, id="../admin/purge_user_data")

    api_mock.assert_not_called()
    sent_msg = interaction.followup.send.call_args.args[0]
    assert "Invalid memory ID" in sent_msg
