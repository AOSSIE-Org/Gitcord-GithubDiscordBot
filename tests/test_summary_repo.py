"""Exercise the registered /summary command without connecting to Discord."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot import bot
from ghdcbot.config.models import BotConfig


@pytest.fixture
def summary(tmp_path):
    config = BotConfig.model_validate(
        {
            "runtime": {
                "data_dir": str(tmp_path),
                "github_adapter": "github",
                "discord_adapter": "discord",
                "storage_adapter": "storage",
            },
            "github": {"org": "example", "repos": {"mode": "deny", "names": ["Blocked"]}},
            "discord": {"guild_id": "123", "token": "fake"},
            "repo_contributor_roles": {"Gitcord": "1", "Blocked": "2"},
        }
    )
    storage = MagicMock()
    client = discord.Client(intents=discord.Intents.none())
    tree = discord.app_commands.CommandTree(client)
    with (
        patch.object(bot, "load_config", return_value=config),
        patch.object(bot, "configure_logging"),
        patch.object(bot, "build_adapter", side_effect=[storage, MagicMock(), MagicMock()]),
        patch.object(bot, "resolve_github_token", return_value="fake"),
        patch.object(bot, "GitHubIdentityReader"),
        patch.object(discord.app_commands, "CommandTree", return_value=tree),
        patch.object(discord.Client, "run"),
    ):
        bot.run_bot("unused.yaml")
    interaction = MagicMock()
    interaction.user.id = 1
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return tree.get_command("summary", guild=discord.Object(id=123)), interaction, storage


@pytest.mark.asyncio
async def test_summary_repo_choices_exclude_denied_names(summary):
    command, interaction, _ = summary
    choices = await command._params["repo"].autocomplete(interaction, "")
    assert [choice.value for choice in choices] == ["Gitcord"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repo", ["bLoCkEd", "owner/repo"])
async def test_summary_rejects_invalid_repo_before_reading_activity(summary, repo):
    command, interaction, storage = summary
    await command.callback(interaction, repo=repo)
    storage.list_contributions.assert_not_called()
    storage.get_identity_links_for_discord_user.assert_not_called()
    interaction.followup.send.assert_awaited_once()
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("repo, expected", [(" Gitcord ", "Gitcord"), (None, None)])
async def test_summary_for_another_member_forwards_optional_repo(summary, repo, expected):
    command, interaction, storage = summary
    member = MagicMock(id=2, mention="@Alice")
    with (
        patch.object(bot, "resolve_discord_to_github", return_value="alice"),
        patch.object(bot, "build_contribution_summary_message", return_value="report") as build,
    ):
        await command.callback(interaction, contributor=member, repo=repo)
    assert build.call_args.args == (storage, "alice")
    assert build.call_args.kwargs["repo"] == expected
    assert "report" in interaction.followup.send.await_args.args[0]
