"""Unit and integration tests for the Release Notes & Changelog Drafter feature."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.cli import main as cli_main
from ghdcbot.engine.release_notes import (
    build_release_notes_draft,
    categorize_pr_title,
    format_release_notes_discord,
    format_release_notes_markdown,
    parse_since_date,
)


def _make_response(
    status_code: int,
    *,
    payload: object = None,
    json_exc: Exception | None = None,
    headers: dict[str, str] | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    if json_exc is not None:
        resp.json.side_effect = json_exc
    else:
        resp.json.return_value = payload
    return resp


class TestReleaseNotesEngine:
    def test_categorize_conventional_commits_and_breaking_changes(self) -> None:
        assert categorize_pr_title("feat(api): add /release-notes") == ("Features", False, "api")
        assert categorize_pr_title("feat!: drop Python 3.10 support") == ("Features", True, None)
        assert categorize_pr_title("fix(bot): handle empty list") == ("Bug Fixes", False, "bot")
        assert categorize_pr_title("docs: update README") == ("Documentation", False, None)
        assert categorize_pr_title("perf: cache repo list") == ("Performance", False, None)
        assert categorize_pr_title("refactor(core): simplify parser") == ("Refactoring", False, "core")
        assert categorize_pr_title("test: add unit tests") == ("Tests", False, None)
        assert categorize_pr_title("chore(deps): bump httpx") == ("Maintenance", False, "deps")

    def test_categorize_label_fallback_when_no_conventional_prefix(self) -> None:
        assert categorize_pr_title("Improve error handling", ["bug"]) == ("Bug Fixes", False, None)
        assert categorize_pr_title("Add dark mode", ["enhancement", "breaking"]) == (
            "Features",
            True,
            None,
        )
        assert categorize_pr_title("Update install guide", ["documentation"]) == (
            "Documentation",
            False,
            None,
        )
        assert categorize_pr_title("Miscellaneous cleanup", []) == ("Other Changes", False, None)

    def test_parse_since_date_variants(self) -> None:
        assert parse_since_date(None) is None
        assert parse_since_date("   ") is None
        assert parse_since_date("2026-01-15") == datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
        assert parse_since_date("2026-01-15T12:30:00Z") == datetime(
            2026, 1, 15, 12, 30, tzinfo=UTC
        )
        assert parse_since_date("2026-01-15T12:30:00+05:30") == datetime(
            2026, 1, 15, 7, 0, tzinfo=UTC
        )
        with pytest.raises(ValueError, match="Invalid date"):
            parse_since_date("not-a-date")
        with pytest.raises(ValueError, match="Invalid date"):
            parse_since_date("0001-01-01T00:00:00+01:00")
        with pytest.raises(ValueError, match="Invalid date"):
            parse_since_date("9999-12-31T23:59:59-01:00")

    def test_build_draft_deduplicates_sorts_and_formats_markdown_and_discord(self) -> None:
        prs = [
            {
                "number": 10,
                "title": "fix: resolve @everyone crash [link](x)",
                "author": "bob",
                "html_url": "https://github.com/org/repo/pull/10",
                "merged_at": "2026-01-10T10:00:00Z",
                "labels": [],
            },
            {
                "number": 10,  # duplicate should be ignored
                "title": "duplicate",
                "author": "bob",
                "html_url": "https://github.com/org/repo/pull/10",
                "merged_at": "2026-01-10T10:00:00Z",
                "labels": [],
            },
            {
                "number": 12,
                "title": "feat!: new workflow engine",
                "author": "Alice",
                "html_url": "https://github.com/org/repo/pull/12",
                "merged_at": "2026-01-12T10:00:00Z",
                "labels": [],
            },
            {
                "number": "bad",  # non-int number ignored
                "title": "ignored",
            },
        ]
        draft = build_release_notes_draft(
            prs,
            org="AOSSIE-Org",
            repo="Gitcord",
            tag_name="v1.0.0",
            since=datetime(2026, 1, 1, tzinfo=UTC),
            base_branch="main",
            incomplete=True,
            discord_by_github={"alice": "111222333"},
        )
        assert draft.total_prs == 2
        assert draft.contributors == ("Alice", "bob")
        assert list(draft.sections.keys()) == ["Breaking Changes", "Features", "Bug Fixes"]

        md = format_release_notes_markdown(draft, include_discord_mentions=True)
        assert "# Release Notes — AOSSIE-Org/Gitcord" in md
        assert "Since `v1.0.0`" in md
        assert "GitHub pagination was incomplete" in md
        assert "### Breaking Changes" in md
        assert "@Alice (<@111222333>)" in md

        dc = format_release_notes_discord(draft, max_length=1900)
        assert len(dc) <= 1900
        assert "@everyone" not in dc  # neutralized with zero-width space
        assert "@\u200beveryone" in dc
        assert "\\[link\\]\\(x\\)" in dc

    def test_empty_draft_rendering(self) -> None:
        draft = build_release_notes_draft([], org="AOSSIE-Org", repo="Gitcord")
        assert draft.total_prs == 0
        assert "No merged pull requests found" in format_release_notes_markdown(draft)
        assert "No merged pull requests found" in format_release_notes_discord(draft)

    def test_empty_discord_draft_respects_max_length(self) -> None:
        draft = build_release_notes_draft(
            [],
            org="AOSSIE-Org",
            repo="Gitcord",
            base_branch="x" * 2500,
            incomplete=True,
        )
        rendered = format_release_notes_discord(draft, max_length=1900)
        assert len(rendered) <= 1900
        assert "GitHub pagination was incomplete" in rendered
        assert "No merged pull requests found" in rendered

    def test_markdown_escapes_html_and_markdown_in_pr_titles(self) -> None:
        draft = build_release_notes_draft(
            [
                {
                    "number": 15,
                    "title": "fix: render <input> & *bold* [link](x)",
                    "author": "alice",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/15",
                    "merged_at": "2026-01-15T00:00:00Z",
                    "labels": [],
                }
            ],
            org="AOSSIE-Org",
            repo="Gitcord",
        )
        md = format_release_notes_markdown(draft)
        assert "&lt;input&gt;" in md
        assert "\\*bold\\*" in md
        assert "\\[link\\](x)" in md
        assert "[#15](https://github.com/AOSSIE-Org/Gitcord/pull/15)" in md


class TestGitHubRestReleaseNotesMethods:
    def test_validate_repo_segment_rejects_traversal(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        for bad in ("", "..", ".", "a/b", "repo?q=1"):
            with pytest.raises(ValueError, match="Invalid repository name"):
                adapter.get_latest_release_or_tag(bad)
            with pytest.raises(ValueError, match="Invalid repository name"):
                adapter.list_merged_pull_requests_since(bad)

    def test_get_latest_release_or_tag_uses_release_then_falls_back_to_tag(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        adapter._request = MagicMock(  # type: ignore[method-assign]
            return_value=_make_response(
                200,
                payload={"tag_name": "v2.1.0", "published_at": "2026-02-01T12:00:00Z"},
            )
        )
        rel = adapter.get_latest_release_or_tag("Gitcord")
        assert rel is not None
        assert rel["tag"] == "v2.1.0"
        assert rel["source"] == "release"
        assert rel["published_at"] == datetime(2026, 2, 1, 12, 0, tzinfo=UTC)

        # 404 on release -> falls back to tags and resolves commit timestamp
        adapter._request = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                _make_response(404),
                _make_response(200, payload=[{"name": "v2.0.0", "commit": {"sha": "abc123"}}]),
                _make_response(
                    200,
                    payload={"commit": {"committer": {"date": "2026-01-20T08:00:00Z"}}},
                ),
            ]
        )
        tag = adapter.get_latest_release_or_tag("Gitcord")
        assert tag == {
            "tag": "v2.0.0",
            "published_at": datetime(2026, 1, 20, 8, 0, tzinfo=UTC),
            "source": "tag",
        }

    def test_get_latest_release_or_tag_raises_on_failed_release_or_unresolvable_tag(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        # HTTP 500 on /releases/latest must NOT silently fall back to tags
        adapter._request = MagicMock(return_value=_make_response(500))  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="status 500"):
            adapter.get_latest_release_or_tag("Gitcord")

        # Invalid JSON on /releases/latest must raise
        adapter._request = MagicMock(  # type: ignore[method-assign]
            return_value=_make_response(200, json_exc=ValueError("bad"))
        )
        with pytest.raises(RuntimeError, match="invalid JSON"):
            adapter.get_latest_release_or_tag("Gitcord")

        # Tag without resolvable commit timestamp must raise
        adapter._request = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                _make_response(404),
                _make_response(200, payload=[{"name": "v2.0.0"}]),
            ]
        )
        with pytest.raises(RuntimeError, match="commit SHA"):
            adapter.get_latest_release_or_tag("Gitcord")

    def test_list_merged_pull_requests_since_filters_and_stops_early(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        since = datetime(2026, 2, 10, 0, 0, tzinfo=UTC)
        page1 = [
            {
                "number": 50,
                "title": "feat: new thing",
                "user": {"login": "alice"},
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/50",
                "updated_at": "2026-02-12T00:00:00Z",
                "merged_at": "2026-02-12T00:00:00Z",
                "base": {"ref": "main"},
                "labels": [{"name": "enhancement"}],
            },
            {
                "number": 49,
                "title": "closed unmerged PR",
                "user": {"login": "bob"},
                "updated_at": "2026-02-11T00:00:00Z",
                "merged_at": None,
                "base": {"ref": "main"},
            },
            {
                "number": 48,
                "title": "feat: wrong base branch",
                "user": {"login": "carol"},
                "updated_at": "2026-02-11T00:00:00Z",
                "merged_at": "2026-02-11T00:00:00Z",
                "base": {"ref": "dev"},
            },
            {
                "number": 47,
                "title": "old PR before since",
                "user": {"login": "dave"},
                "updated_at": "2026-02-05T00:00:00Z",
                "merged_at": "2026-02-05T00:00:00Z",
                "base": {"ref": "main"},
            },
        ]
        adapter._request = MagicMock(  # type: ignore[method-assign]
            return_value=_make_response(
                200,
                payload=page1,
                headers={"Link": '<https://api.github.com/next>; rel="next"'},
            )
        )
        prs, incomplete = adapter.list_merged_pull_requests_since(
            "Gitcord", since=since, base_branch="main"
        )
        assert incomplete is False
        assert len(prs) == 1
        assert prs[0]["number"] == 50
        assert prs[0]["labels"] == ["enhancement"]
        # Stopped early on PR #47, so page 2 was never requested
        assert adapter._request.call_count == 1
        assert adapter._request.call_args.kwargs["params"]["base"] == "main"

    def test_list_merged_pull_requests_since_marks_incomplete_on_bad_json(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        adapter._request = MagicMock(  # type: ignore[method-assign]
            return_value=_make_response(200, json_exc=ValueError("bad json"))
        )
        prs, incomplete = adapter.list_merged_pull_requests_since("Gitcord")
        assert prs == []
        assert incomplete is True

    def test_list_merged_pull_requests_since_follows_next_link_even_on_short_page(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        page1 = [
            {
                "number": 2,
                "title": "feat: page1",
                "user": {"login": "alice"},
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/2",
                "updated_at": "2026-02-12T00:00:00Z",
                "merged_at": "2026-02-12T00:00:00Z",
            }
        ]
        page2 = [
            {
                "number": 1,
                "title": "fix: page2",
                "user": {"login": "bob"},
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/1",
                "updated_at": "2026-02-11T00:00:00Z",
                "merged_at": "2026-02-11T00:00:00Z",
            }
        ]
        adapter._request = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                _make_response(
                    200,
                    payload=page1,
                    headers={"Link": '<https://api.github.com/next?page=2>; rel="next"'},
                ),
                _make_response(200, payload=page2, headers={}),
            ]
        )
        prs, incomplete = adapter.list_merged_pull_requests_since("Gitcord")
        assert incomplete is False
        assert [p["number"] for p in prs] == [2, 1]

    def test_list_merged_pull_requests_since_follows_next_link_on_empty_page(self) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        page2 = [
            {
                "number": 9,
                "title": "feat: after empty page",
                "user": {"login": "alice"},
                "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/9",
                "updated_at": "2026-02-12T00:00:00Z",
                "merged_at": "2026-02-12T00:00:00Z",
            }
        ]
        adapter._request = MagicMock(  # type: ignore[method-assign]
            side_effect=[
                _make_response(
                    200,
                    payload=[],
                    headers={"Link": '<https://api.github.com/next?page=2>; rel="next"'},
                ),
                _make_response(200, payload=page2, headers={}),
            ]
        )
        prs, incomplete = adapter.list_merged_pull_requests_since("Gitcord")
        assert incomplete is False
        assert [p["number"] for p in prs] == [9]

    @pytest.mark.parametrize(
        "bad_entry",
        [
            None,
            {"number": 2, "merged_at": "not-a-timestamp"},
            {"merged_at": "2026-02-12T00:00:00Z"},
        ],
    )
    def test_list_merged_pull_requests_since_marks_incomplete_on_malformed_entry(
        self, bad_entry: object
    ) -> None:
        adapter = GitHubRestAdapter(token="tok", org="AOSSIE-Org", api_base="https://api.github.com")
        valid_entry = {
            "number": 10,
            "title": "fix: valid pr",
            "user": {"login": "bob"},
            "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/10",
            "updated_at": "2026-02-12T00:00:00Z",
            "merged_at": "2026-02-12T00:00:00Z",
        }
        adapter._request = MagicMock(  # type: ignore[method-assign]
            return_value=_make_response(200, payload=[bad_entry, valid_entry], headers={})
        )
        prs, incomplete = adapter.list_merged_pull_requests_since("Gitcord")
        assert incomplete is True
        assert [p["number"] for p in prs] == [10]


class TestReleaseNotesCLI:
    def test_cli_release_notes_json_output(self, capsys: pytest.CaptureFixture[str]) -> None:
        fake_cfg = MagicMock()
        fake_cfg.github.org = "AOSSIE-Org"
        fake_cfg.github.repos = None
        fake_reader = MagicMock()
        fake_reader.get_latest_release_or_tag.return_value = {
            "tag": "v1.0.0",
            "published_at": datetime(2026, 1, 1, tzinfo=UTC),
            "source": "release",
        }
        fake_reader.list_merged_pull_requests_since.return_value = (
            [
                {
                    "number": 7,
                    "title": "feat: add release notes",
                    "author": "alice",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/7",
                    "merged_at": "2026-01-05T00:00:00Z",
                    "labels": [],
                }
            ],
            False,
        )
        with (
            patch("ghdcbot.cli._build_release_notes_context", return_value=(fake_cfg, fake_reader)),
            patch.object(
                sys,
                "argv",
                ["ghdcbot", "--config", "cfg.yaml", "release-notes", "--repo", "Gitcord", "--format", "json"],
            ),
        ):
            cli_main()
        out = json.loads(capsys.readouterr().out)
        assert out["org"] == "AOSSIE-Org"
        assert out["repo"] == "Gitcord"
        assert out["tag_name"] == "v1.0.0"
        assert out["total_prs"] == 1
        assert "Features" in out["sections"]

    def test_cli_release_notes_include_discord_mentions_handles_uninitialized_storage(
        self, tmp_path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode

        data_dir = tmp_path / "fresh_data"
        data_dir.mkdir()
        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(data_dir),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="AOSSIE-Org", token="t"),
            discord=DiscordConfig(guild_id="12345", token="d"),
        )
        fake_reader = MagicMock()
        fake_reader.get_latest_release_or_tag.return_value = {
            "tag": "v1.0.0",
            "published_at": datetime(2026, 1, 1, tzinfo=UTC),
            "source": "release",
        }
        fake_reader.list_merged_pull_requests_since.return_value = (
            [
                {
                    "number": 8,
                    "title": "fix: safe fallback",
                    "author": "bob",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/8",
                    "merged_at": "2026-01-06T00:00:00Z",
                    "labels": [],
                }
            ],
            False,
        )
        with (
            patch("ghdcbot.cli.load_config", return_value=cfg) as mock_load,
            patch("ghdcbot.cli.resolve_github_token", return_value="t"),
            patch("ghdcbot.cli.build_adapter", return_value=fake_reader) as mock_build_adapter,
            patch.object(
                sys,
                "argv",
                [
                    "ghdcbot",
                    "--config",
                    "cfg.yaml",
                    "release-notes",
                    "--repo",
                    "Gitcord",
                    "--include-discord-mentions",
                ],
            ),
        ):
            cli_main()
        out = capsys.readouterr().out
        assert "# Release Notes — AOSSIE-Org/Gitcord" in out
        assert "fix: safe fallback by @bob" in out
        mock_load.assert_called_once_with("cfg.yaml", write_remote_cache=False)
        mock_build_adapter.assert_called_once()
        # Read-only CLI lookup must not create any files in a fresh data_dir
        assert list(data_dir.iterdir()) == []

    def test_cli_release_notes_include_discord_mentions_with_existing_db(
        self, tmp_path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from ghdcbot.adapters.storage.sqlite import SqliteStorage

        storage = SqliteStorage(str(tmp_path))
        storage.init_schema()
        storage.create_identity_claim(
            "987654321", "bob", "code", datetime(2099, 1, 1, tzinfo=UTC)
        )
        storage.mark_identity_verified("987654321", "bob")

        fake_cfg = MagicMock()
        fake_cfg.github.org = "AOSSIE-Org"
        fake_cfg.github.repos = None
        fake_cfg.runtime.data_dir = str(tmp_path)
        fake_reader = MagicMock()
        fake_reader.get_latest_release_or_tag.return_value = {
            "tag": "v1.0.0",
            "published_at": datetime(2026, 1, 1, tzinfo=UTC),
            "source": "release",
        }
        fake_reader.list_merged_pull_requests_since.return_value = (
            [
                {
                    "number": 8,
                    "title": "fix: existing db mention",
                    "author": "bob",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/8",
                    "merged_at": "2026-01-06T00:00:00Z",
                    "labels": [],
                }
            ],
            False,
        )
        with (
            patch("ghdcbot.cli._build_release_notes_context", return_value=(fake_cfg, fake_reader)),
            patch.object(
                sys,
                "argv",
                [
                    "ghdcbot",
                    "--config",
                    "cfg.yaml",
                    "release-notes",
                    "--repo",
                    "Gitcord",
                    "--include-discord-mentions",
                ],
            ),
        ):
            cli_main()
        out = capsys.readouterr().out
        assert "@bob (<@987654321>)" in out


class TestReleaseNotesAttachmentCondition:
    def test_attachment_only_when_output_exceeds_discord_limit(self) -> None:
        short_draft = build_release_notes_draft(
            [
                {
                    "number": 1,
                    "title": "feat: small change",
                    "author": "alice",
                    "html_url": "https://github.com/AOSSIE-Org/Gitcord/pull/1",
                    "merged_at": "2026-01-02T00:00:00Z",
                }
            ],
            org="AOSSIE-Org",
            repo="Gitcord",
        )
        short_summary = format_release_notes_discord(short_draft)
        short_md = format_release_notes_markdown(short_draft)
        assert len(short_md) <= 1900
        assert "see attached `.md` file" not in short_summary

        many_prs = [
            {
                "number": i,
                "title": f"feat: implement feature number {i} with a longer description",
                "author": "alice",
                "html_url": f"https://github.com/AOSSIE-Org/Gitcord/pull/{i}",
                "merged_at": "2026-01-02T00:00:00Z",
            }
            for i in range(1, 35)
        ]
        long_draft = build_release_notes_draft(many_prs, org="AOSSIE-Org", repo="Gitcord")
        long_summary = format_release_notes_discord(long_draft)
        long_md = format_release_notes_markdown(long_draft)
        assert len(long_md) > 1900 or "see attached `.md` file" in long_summary

    def test_contributor_truncation_emits_attachment_marker(self) -> None:
        prs = [
            {
                "number": i,
                "title": "feat: " + ("x" * 37),
                "author": f"user{i}",
                "html_url": f"https://github.com/o/r/pull/{i}",
                "merged_at": "2026-01-02T00:00:00Z",
            }
            for i in range(1, 18)
        ]
        draft = build_release_notes_draft(prs, org="o", repo="r")
        summary = format_release_notes_discord(draft, max_length=1900)
        assert len(summary) <= 1900
        assert "see attached `.md` file" in summary

    def test_discord_command_attaches_full_markdown_when_truncated(self, tmp_path) -> None:
        import asyncio
        from unittest.mock import AsyncMock

        import discord

        from ghdcbot.bot import run_bot
        from ghdcbot.config.models import (
            BotConfig,
            DiscordConfig,
            GitHubConfig,
            RuntimeConfig,
        )
        from ghdcbot.core.modes import RunMode

        cfg = BotConfig(
            runtime=RuntimeConfig(
                mode=RunMode.DRY_RUN,
                data_dir=str(tmp_path),
                github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
                discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
                storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
            ),
            github=GitHubConfig(org="AOSSIE-Org", token="t"),
            discord=DiscordConfig(guild_id="12345", token="d"),
        )
        many_prs = [
            {
                "number": i,
                "title": f"feat: implement feature number {i} with a longer description",
                "author": f"user{i}",
                "html_url": f"https://github.com/AOSSIE-Org/Gitcord/pull/{i}",
                "merged_at": "2026-01-02T00:00:00Z",
                "labels": [],
            }
            for i in range(1, 35)
        ]
        github_adapter = MagicMock()
        github_adapter.get_latest_release_or_tag.return_value = None
        github_adapter.list_merged_pull_requests_since.return_value = (many_prs, False)

        captured: list[discord.app_commands.CommandTree] = []
        orig_tree_init = discord.app_commands.CommandTree.__init__

        def mock_tree_init(tree_self, client) -> None:
            captured.append(tree_self)
            orig_tree_init(tree_self, client)

        def fake_build_adapter(name: str, **kwargs):
            if "data_dir" in kwargs:
                return MagicMock()
            if "org" in kwargs:
                return github_adapter
            return MagicMock()

        with (
            patch("ghdcbot.bot.load_config", return_value=cfg),
            patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
            patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
            patch("ghdcbot.bot.GitHubIdentityReader"),
            patch("ghdcbot.bot.IdentityLinkService"),
            patch("ghdcbot.bot.SocialProfileService"),
            patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
            patch("discord.Client.run", side_effect=SystemExit(0)),
        ):
            with pytest.raises(SystemExit):
                run_bot("dummy.yaml")

        cmd = next(
            c
            for c in captured[0].get_commands(guild=discord.Object(id=12345))
            if c.name == "release-notes"
        )
        interaction = MagicMock()
        interaction.user.id = 42
        interaction.response.defer = AsyncMock()
        interaction.followup.send = AsyncMock()

        asyncio.run(cmd.callback(interaction, repo="Gitcord"))
        interaction.followup.send.assert_awaited_once()
        kwargs = interaction.followup.send.call_args.kwargs
        assert "see attached `.md` file" in kwargs["content"]
        attached = kwargs["file"]
        assert attached.filename == "release-notes-Gitcord.md"
        attached_text = attached.fp.read().decode("utf-8")
        assert "# Release Notes — AOSSIE-Org/Gitcord" in attached_text
        assert "#34" in attached_text
        assert "#1" in attached_text
