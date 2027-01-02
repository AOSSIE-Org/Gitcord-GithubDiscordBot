"""Tests for /summarize-pr (PR summary engine, GitHub files helper, and Discord command)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.config.models import (
    BotConfig,
    DiscordConfig,
    GitHubConfig,
    RepoFilterConfig,
    RuntimeConfig,
)
from ghdcbot.engine.pr_summary import (
    PRSummary,
    _parse_three_bullets,
    build_pr_summary_embed,
    format_pr_summary_text,
    summarize_pull_request,
)


def _make_pr(
    *,
    title: str = "Add retry logic to webhook client",
    body: str = "<!-- template -->\nImplements exponential backoff for transient 5xx errors.",
    state: str = "open",
    draft: bool = False,
    merged: bool = False,
    mergeable: bool | None = True,
    author: str = "octocat",
    number: int = 42,
    changed_files: int = 2,
    additions: int = 45,
    deletions: int = 10,
) -> dict:
    return {
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "draft": draft,
        "merged": merged,
        "mergeable": mergeable,
        "user": {"login": author},
        "html_url": f"https://github.com/test-org/my-repo/pull/{number}",
        "changed_files": changed_files,
        "additions": additions,
        "deletions": deletions,
    }


def _make_files(*, include_tests: bool = True) -> list[dict]:
    files = [
        {
            "filename": "src/ghdcbot/adapters/webhook.py",
            "additions": 30,
            "deletions": 8,
            "patch": "@@ -1,3 +1,5 @@\n+retry_backoff()",
        }
    ]
    if include_tests:
        files.append(
            {
                "filename": "tests/test_webhook.py",
                "additions": 15,
                "deletions": 2,
                "patch": "@@ -1,2 +1,4 @@\n+def test_retry(): pass",
            }
        )
    return files


class TestGitHubRestGetPullRequestFiles:
    def test_returns_list_on_200(self) -> None:
        adapter = GitHubRestAdapter(
            org="org", api_base="https://api.github.com", token="test-token"
        )
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = [{"filename": "a.py", "additions": 5, "deletions": 1}]
        with patch.object(adapter, "_request", return_value=mock_resp) as mock_req:
            result = adapter.get_pull_request_files("org", "repo", 12, per_page=50)
        assert result == [{"filename": "a.py", "additions": 5, "deletions": 1}]
        mock_req.assert_called_once_with(
            "GET",
            "/repos/org/repo/pulls/12/files",
            params={"per_page": 50},
        )

    def test_returns_none_on_non_200(self) -> None:
        adapter = GitHubRestAdapter(
            org="org", api_base="https://api.github.com", token="test-token"
        )
        mock_resp = MagicMock(status_code=404)
        with patch.object(adapter, "_request", return_value=mock_resp):
            result = adapter.get_pull_request_files("org", "repo", 99)
        assert result is None


class TestParseThreeBullets:
    def test_parses_dash_and_numbered_bullets(self) -> None:
        raw = "- First change\n- Second context\n- Third focus"
        assert _parse_three_bullets(raw) == ("First change", "Second context", "Third focus")

        numbered = "1. One\n2. Two\n3. Three"
        assert _parse_three_bullets(numbered) == ("One", "Two", "Three")

    def test_returns_none_when_fewer_than_three(self) -> None:
        assert _parse_three_bullets("- Only one\n- Only two") is None


class TestSummarizePullRequestHeuristic:
    def test_offline_heuristic_summary_and_sanitization(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        adapter = MagicMock()
        adapter.get_pull_request.return_value = _make_pr(
            title="Fix @everyone and <@123> in <#456> @here",
            body="Resolves @everyone leak in parser.",
            draft=True,
            mergeable=False,
            additions=400,
            deletions=200,
            changed_files=3,
        )
        adapter.get_pull_request_files.return_value = _make_files(include_tests=False)

        summary = summarize_pull_request(adapter, "test-org", "my-repo", 42)
        assert summary is not None
        assert summary.source == "heuristic"
        assert summary.state == "draft"
        assert len(summary.bullets) == 3
        assert "@everyone" not in summary.title
        assert "@here" not in summary.title
        for bullet in summary.bullets:
            assert "@everyone" not in bullet
            assert "@here" not in bullet
            assert "<@123>" not in bullet
            assert "<#456>" not in bullet
        assert "large diff" in summary.bullets[2].lower()
        assert "no test files changed" in summary.bullets[2].lower()
        assert "draft" in summary.bullets[2].lower()
        assert "merge conflicts" in summary.bullets[2].lower()

    def test_missing_body_uses_fallback_context(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        adapter = MagicMock()
        adapter.get_pull_request.return_value = _make_pr(body="")
        adapter.get_pull_request_files.return_value = _make_files(include_tests=True)

        summary = summarize_pull_request(adapter, "test-org", "my-repo", 42)
        assert summary is not None
        assert "No PR description provided" in summary.bullets[1]
        assert "includes test updates" in summary.bullets[2].lower()

    def test_returns_none_when_pr_missing(self) -> None:
        adapter = MagicMock()
        adapter.get_pull_request.return_value = None
        assert summarize_pull_request(adapter, "test-org", "my-repo", 404) is None


class TestSummarizePullRequestAI:
    def test_gemini_summary_used_when_available(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        adapter = MagicMock()
        adapter.get_pull_request.return_value = _make_pr()
        adapter.get_pull_request_files.return_value = _make_files()

        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": (
                                    "- **What changed:** Added retry helper.\n"
                                    "- **Context:** Prevents 5xx flakes.\n"
                                    "- **Reviewer focus:** Check backoff bounds."
                                )
                            }
                        ]
                    }
                }
            ]
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.return_value = mock_resp

        with patch("ghdcbot.engine.pr_summary.httpx.Client", return_value=mock_client):
            summary = summarize_pull_request(adapter, "test-org", "my-repo", 42)

        assert summary is not None
        assert summary.source == "gemini"
        assert summary.bullets[0] == "**What changed:** Added retry helper."

    def test_openai_summary_fallback_when_gemini_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "fake-openai-key")

        adapter = MagicMock()
        adapter.get_pull_request.return_value = _make_pr()
        adapter.get_pull_request_files.return_value = _make_files()

        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {
            "choices": [
                {
                    "message": {
                        "content": (
                            "- **What changed:** Updated parser.\n"
                            "- **Context:** Fixes edge case.\n"
                            "- **Reviewer focus:** Verify regex."
                        )
                    }
                }
            ]
        }
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.return_value = mock_resp

        with patch("ghdcbot.engine.pr_summary.httpx.Client", return_value=mock_client):
            summary = summarize_pull_request(adapter, "test-org", "my-repo", 42)

        assert summary is not None
        assert summary.source == "openai"
        assert summary.bullets[1] == "**Context:** Fixes edge case."

    def test_falls_back_to_heuristic_on_ai_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)

        adapter = MagicMock()
        adapter.get_pull_request.return_value = _make_pr()
        adapter.get_pull_request_files.return_value = _make_files()

        mock_resp = MagicMock(status_code=500)
        mock_client = MagicMock()
        mock_client.__enter__.return_value.post.return_value = mock_resp

        with patch("ghdcbot.engine.pr_summary.httpx.Client", return_value=mock_client):
            summary = summarize_pull_request(adapter, "test-org", "my-repo", 42)

        assert summary is not None
        assert summary.source == "heuristic"


class TestEmbedAndTextFormatting:
    def test_build_embed_and_text(self) -> None:
        summary = PRSummary(
            repo="my-repo",
            number=7,
            title="Fix bug",
            author="alice",
            html_url="https://github.com/org/my-repo/pull/7",
            state="merged",
            bullets=("Bullet 1", "Bullet 2", "Bullet 3"),
            source="heuristic",
            files_changed=3,
            additions=20,
            deletions=5,
        )
        embed = build_pr_summary_embed(summary, "org")
        assert "my-repo#7" in (embed.title or "")
        assert "Bullet 1" in (embed.description or "")
        assert "Offline summary (heuristic)" in (embed.footer.text or "")

        text = format_pr_summary_text(summary)
        assert "PR Summary: my-repo#7" in text
        assert "• Bullet 2" in text
        assert "<https://github.com/org/my-repo/pull/7>" in text


class TestSummarizePrBotCommand:
    @pytest.mark.asyncio
    async def test_summarize_pr_command_and_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.setenv("DISCORD_TOKEN", "fake-discord-token")

        from ghdcbot.bot import run_bot

        cfg = BotConfig(
            runtime=RuntimeConfig(
                data_dir="./data",
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(
                org="test-org",
                repos=RepoFilterConfig(mode="allow", names=["Knowledge-Agent", "Devr.AI"]),
            ),
            discord=DiscordConfig(
                guild_id="123",
                token="fake-discord-token",
            ),
        )

        captured: list[discord.app_commands.CommandTree] = []
        orig_init = discord.app_commands.CommandTree.__init__

        def mock_tree_init(self_tree: Any, client: Any) -> None:
            orig_init(self_tree, client)
            captured.append(self_tree)

        mock_gh = MagicMock()
        mock_gh.list_org_repo_names.return_value = ["Knowledge-Agent", "Devr.AI"]
        mock_gh.get_pull_request.return_value = _make_pr(number=15)
        mock_gh.get_pull_request_files.return_value = _make_files()

        with (
            patch("ghdcbot.bot.load_config", return_value=cfg),
            patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
            patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
            patch("ghdcbot.bot.GitHubIdentityReader"),
            patch("ghdcbot.bot.IdentityLinkService"),
            patch("ghdcbot.bot.SocialProfileService"),
            patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
            patch("discord.Client.run", side_effect=SystemExit(0)),
        ):
            try:
                run_bot("dummy.yaml")
            except SystemExit:
                pass

        assert len(captured) == 1
        tree = captured[0]
        cmds = [
            c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "summarize-pr"
        ]
        assert len(cmds) == 1
        cmd = cmds[0]

        # Autocomplete check
        ac_cb = cmd._params["repo"].autocomplete
        choices = await ac_cb(MagicMock(), "know")
        assert len(choices) == 1
        assert choices[0].value == "Knowledge-Agent"

        # 1. Happy path: sends embed ephemerally
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=999),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await cmd.callback(interaction, 15, "Knowledge-Agent")
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        interaction.followup.send.assert_awaited_once()
        assert "embed" in interaction.followup.send.call_args.kwargs

        # 2. Embed failure falls back to plain text with suppress_embeds=True
        http_err = discord.HTTPException(MagicMock(status=400, reason="Bad Request"), "fail")
        interaction_fb = SimpleNamespace(
            user=SimpleNamespace(id=999),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock(side_effect=[http_err, None])),
        )
        await cmd.callback(interaction_fb, 15, "Knowledge-Agent")
        assert interaction_fb.followup.send.await_count == 2
        second_call = interaction_fb.followup.send.call_args_list[1]
        assert second_call.kwargs.get("suppress_embeds") is True
        assert "PR Summary: Knowledge-Agent#15" in second_call.args[0]

        # 3. PR not found
        mock_gh.get_pull_request.return_value = None
        interaction_nf = SimpleNamespace(
            user=SimpleNamespace(id=999),
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await cmd.callback(interaction_nf, 9999, "Knowledge-Agent")
        assert "not found" in interaction_nf.followup.send.call_args.args[0].lower()
