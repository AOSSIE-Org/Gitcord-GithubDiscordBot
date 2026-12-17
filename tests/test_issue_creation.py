"""Tests for issue creation feature."""

import sqlite3
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from ghdcbot.adapters.github.rest import GitHubRestAdapter
from ghdcbot.adapters.storage.sqlite import SqliteStorage
from ghdcbot.config.models import NotificationConfig
from ghdcbot.core.models import ContributionEvent
from ghdcbot.core.modes import MutationPolicy, RunMode
from ghdcbot.engine.issue_creation import (
    build_issue_created_embed,
    format_issue_creation_audit_context,
    validate_issue_params,
)
from ghdcbot.engine.notifications import (
    send_created_issue_channel_notification,
    send_issue_opened_channel_notification,
    update_issue_channel_announcement_for_event,
)


class _IssueCreationStorage:
    def __init__(self) -> None:
        self.claims: set[str] = set()
        self.announcement: dict | None = None
        self.save_failures = 0
        self.save_attempts: list[dict[str, object]] = []

    def claim_notification_sent(
        self,
        dedupe_key: str,
        event: ContributionEvent,
        discord_user_id: str,
        channel_id: str | None,
        target_github_user: str | None = None,
    ) -> bool:
        if dedupe_key in self.claims:
            return False
        self.claims.add(dedupe_key)
        return True

    def release_notification_claim(self, dedupe_key: str) -> None:
        self.claims.discard(dedupe_key)

    def save_issue_channel_announcement(self, **kwargs: object) -> None:
        self.save_attempts.append(dict(kwargs))
        if self.save_failures:
            self.save_failures -= 1
            raise RuntimeError("temporary storage failure")
        self.announcement = dict(kwargs)

    def get_issue_channel_announcement(self, repo: str, issue_number: int) -> dict | None:
        if not self.announcement:
            return None
        return {
            "repo": repo,
            "issue_number": issue_number,
            "channel_id": self.announcement["channel_id"],
            "message_id": self.announcement["message_id"],
            "status": self.announcement.get("status") or "open",
            "issue_title": self.announcement.get("issue_title"),
            "author_github": self.announcement.get("author_github"),
            "author_discord_id": self.announcement.get("author_discord_id"),
            "assignee_github": self.announcement.get("assignee_github"),
            "created_at": self.announcement.get("created_at"),
        }

    def update_issue_channel_announcement(
        self,
        repo: str,
        issue_number: int,
        *,
        status: str | None = None,
        assignee_github: str | None = None,
        clear_assignee: bool = False,
        issue_title: str | None = None,
    ) -> None:
        if not self.announcement:
            return
        if status is not None:
            self.announcement["status"] = status
        if clear_assignee:
            self.announcement["assignee_github"] = None
        elif assignee_github is not None:
            self.announcement["assignee_github"] = assignee_github
        if issue_title is not None:
            self.announcement["issue_title"] = issue_title

    def append_audit_event(self, context: dict) -> None:
        return None


class _IssueCreationDiscordWriter:
    def __init__(self, post_succeeds: bool = True) -> None:
        self.post_succeeds = post_succeeds
        self.posts: list[tuple[str, str, list[dict] | None]] = []
        self.edits: list[tuple[str, str, str, list[dict] | None]] = []

    def create_message(
        self,
        channel_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> str | None:
        self.posts.append((channel_id, content, embeds))
        return "9001" if self.post_succeeds else None

    def edit_message(
        self,
        channel_id: str,
        message_id: str,
        content: str,
        *,
        embeds: list[dict] | None = None,
    ) -> bool:
        self.edits.append((channel_id, message_id, content, embeds))
        return True


def _active_mutation_policy(
    *,
    discord_write_allowed: bool = True,
    mode: RunMode = RunMode.ACTIVE,
) -> MutationPolicy:
    return MutationPolicy(
        mode=mode,
        github_write_allowed=True,
        discord_write_allowed=discord_write_allowed,
    )


def test_validate_issue_params_valid() -> None:
    ok, err = validate_issue_params("Valid Title", "my-repo", "org")
    assert ok is True
    assert err == ""

def test_validate_issue_params_empty_title() -> None:
    ok, err = validate_issue_params("", "my-repo", "org")
    assert ok is False
    assert "empty" in err.lower()

def test_validate_issue_params_title_too_long() -> None:
    long_title = "A" * 257
    ok, err = validate_issue_params(long_title, "my-repo", "org")
    assert ok is False
    assert "too long" in err.lower()

def test_validate_issue_params_empty_repo() -> None:
    ok, err = validate_issue_params("Title", "", "org")
    assert ok is False
    assert "empty" in err.lower()

def test_validate_issue_params_invalid_repo() -> None:
    ok, err = validate_issue_params("Title", "my repo", "org")
    assert ok is False
    assert "invalid" in err.lower()

def test_build_issue_created_embed() -> None:
    issue_data = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")
    
    assert embed["title"] == "✅ Issue Created Successfully"
    assert embed["url"] == "https://github.com/org/repo/issues/42"
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert "testuser" in fields["Creator"]
    assert "123" in fields["Creator"]
    assert "repo" in fields["Repository"]
    assert "42" in fields["Issue"]

def test_build_issue_created_embed_with_labels() -> None:
    issue_data = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
        "labels": [{"name": "bug"}, "urgent"]
    }
    embed = build_issue_created_embed(issue_data, "org", "repo", "testuser", "123")
    
    fields = {f["name"]: f["value"] for f in embed["fields"]}
    assert fields["Labels"] == "`bug`, `urgent`"

def test_format_issue_creation_audit_context() -> None:
    ctx = format_issue_creation_audit_context("org", "repo", 42, "Title", "user", "123")
    assert ctx["action"] == "issue_created_from_discord"
    assert ctx["issue_number"] == 42
    assert ctx["creator_github"] == "user"

def test_list_org_repo_names(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    # Mock _list_repos to return some dicts
    def mock_list_repos():
        yield {"name": "repo1"}
        yield {"name": "repo2"}
        yield {"id": 123} # No name, should be skipped
        
    monkeypatch.setattr(adapter, "_list_repos", mock_list_repos)
    
    names = adapter.list_org_repo_names()
    assert names == ["repo1", "repo2"]

def test_list_org_repo_names_caching(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    call_count = 0
    def mock_list_repos():
        nonlocal call_count
        call_count += 1
        yield {"name": "repo1"}
        
    monkeypatch.setattr(adapter, "_list_repos", mock_list_repos)
    
    # First call should hit the mocked _list_repos
    names1 = adapter.list_org_repo_names()
    assert names1 == ["repo1"]
    assert call_count == 1
    
    # Second call should use cache
    names2 = adapter.list_org_repo_names()
    assert names2 == ["repo1"]
    assert call_count == 1  # Still 1
    
    # Explicit invalidation should cause another hit
    adapter.invalidate_repo_cache()
    names3 = adapter.list_org_repo_names()
    assert names3 == ["repo1"]
    assert call_count == 2

def test_create_issue_success(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_response.json.return_value = {"number": 1, "title": "Test"}
    mock_response.headers = {}
    
    mock_client = MagicMock()
    mock_client.post.return_value = mock_response
    monkeypatch.setattr(adapter, "_client", mock_client)
    
    issue = adapter.create_issue("org", "repo", "Test", "Body", ["bug"])
    
    assert issue is not None
    assert issue["number"] == 1
    mock_client.post.assert_called_once()
    _, kwargs = mock_client.post.call_args
    assert kwargs["json"] == {"title": "Test", "body": "Body", "labels": ["bug"]}

def test_create_issue_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = GitHubRestAdapter("token", "org", "http://api")
    
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.headers = {}
    
    mock_client = MagicMock()
    mock_client.post.return_value = mock_response
    monkeypatch.setattr(adapter, "_client", mock_client)
    
    issue = adapter.create_issue("org", "repo", "Test", "Body")
    
    assert issue is None


def test_created_issue_posts_to_mapped_channel_and_persists_creator() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()
    issue = {
        "number": 42,
        "title": "Bug found",
        "html_url": "https://github.com/org/repo/issues/42",
        "state": "open",
        "labels": [{"name": "bug"}],
        "created_at": "2026-12-17T04:00:00+00:00",
    }

    sent = send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is True
    assert writer.posts[0][0] == "12345"
    description = writer.posts[0][2][0]["description"]
    assert "Created by @alice (<@777>)" in description
    assert "Labels: `bug`" in description
    assert storage.announcement["author_github"] == "alice"
    assert storage.announcement["author_discord_id"] == "777"


@pytest.mark.parametrize(
    "policy",
    [
        _active_mutation_policy(mode=RunMode.DRY_RUN),
        _active_mutation_policy(discord_write_allowed=False),
    ],
    ids=["dry-run", "discord-write-disabled"],
)
def test_created_issue_announcement_respects_mutation_policy(policy: MutationPolicy) -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()

    sent = send_created_issue_channel_notification(
        issue_data={"number": 49, "title": "Policy"},
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=policy,
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is False
    assert storage.claims == set()
    assert writer.posts == []


def test_created_issue_resolves_route_repo_case_insensitively() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()

    sent = send_created_issue_channel_notification(
        issue_data={
            "number": 50,
            "title": "Canonical route",
            "html_url": "https://github.com/org/Repo/issues/50",
        },
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"REPO": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is True
    assert writer.posts[0][0] == "12345"
    assert storage.announcement["repo"] == "Repo"
    assert "issue_opened_channel:Repo:50:12345" in storage.claims


def test_created_issue_lifecycle_uses_github_repo_name(tmp_path) -> None:
    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    writer = _IssueCreationDiscordWriter()

    sent = send_created_issue_channel_notification(
        issue_data={
            "number": 52,
            "title": "Canonical lifecycle",
            "html_url": "https://github.com/org/Repo/issues/52",
            "created_at": "2026-12-18T00:00:00+00:00",
        },
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"REPO": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )
    event = ContributionEvent(
        github_user="bob",
        event_type="issue_assigned",
        repo="Repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 52, "title": "Canonical lifecycle"},
    )
    updated = update_issue_channel_announcement_for_event(
        event,
        storage,
        writer,
        _active_mutation_policy(),
        NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True),
        "org",
    )

    tracked = storage.get_issue_channel_announcement("Repo", 52)
    assert sent is True
    assert updated is True
    assert tracked is not None
    assert tracked["author_github"] == "alice"
    assert tracked["author_discord_id"] == "777"
    assert len(writer.edits) == 1
    assert writer.edits[0][1] == "9001"


def test_created_issue_tracking_retries_with_same_message_id() -> None:
    storage = _IssueCreationStorage()
    storage.save_failures = 1
    writer = _IssueCreationDiscordWriter()

    sent = send_created_issue_channel_notification(
        issue_data={"number": 51, "title": "Retry tracking"},
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is True
    assert len(writer.posts) == 1
    assert len(storage.save_attempts) == 2
    assert [attempt["message_id"] for attempt in storage.save_attempts] == ["9001", "9001"]
    assert storage.announcement["message_id"] == "9001"


def test_created_issue_deduplicates_against_channel_poller() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()
    issue = {"number": 44, "title": "Duplicate", "created_at": "2026-12-17T04:00:00+00:00"}

    first = send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )
    poller_event = ContributionEvent(
        github_user="alice",
        event_type="issue_opened",
        repo="repo",
        created_at=datetime.now(UTC),
        payload={
            "issue_number": 44,
            "title": "Duplicate",
            "labels": [],
            "created_at": "2026-12-17T04:00:00+00:00",
        },
    )
    second = send_issue_opened_channel_notification(
        poller_event,
        storage,
        writer,
        MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True),
        NotificationConfig(enabled=True, issue_opened=True),
        {"repo": "12345"},
        "org",
    )

    assert first is True
    assert second is False
    assert len(writer.posts) == 1


def test_issue_lifecycle_preserves_created_issue_creator() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()
    issue = {"number": 45, "title": "Lifecycle", "created_at": "2026-12-17T04:00:00+00:00"}
    send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )
    event = ContributionEvent(
        github_user="bot",
        event_type="issue_assigned",
        repo="repo",
        created_at=datetime.now(UTC),
        payload={"issue_number": 45, "title": "Lifecycle", "assignee": "bob"},
    )

    updated = update_issue_channel_announcement_for_event(
        event,
        storage,
        writer,
        MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=True, discord_write_allowed=True),
        NotificationConfig(enabled=True, update_issue_channel_on_lifecycle=True),
        "org",
    )

    assert updated is True
    description = writer.edits[0][3][0]["description"]
    assert "Created by @alice (<@777>)" in description


def test_created_issue_post_failure_releases_dedupe_claim() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter(post_succeeds=False)
    issue = {"number": 46, "title": "Retry", "created_at": "2026-12-17T04:00:00+00:00"}

    sent = send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )
    writer.post_succeeds = True
    retry = send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={"repo": "12345"},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is False
    assert retry is True


def test_created_issue_without_mapped_channel_is_isolated() -> None:
    storage = _IssueCreationStorage()
    writer = _IssueCreationDiscordWriter()
    issue = {"number": 47, "title": "No route"}

    sent = send_created_issue_channel_notification(
        issue_data=issue,
        repo="repo",
        storage=storage,
        discord_writer=writer,
        policy=_active_mutation_policy(),
        pr_open_channels={},
        github_org="org",
        creator_github="alice",
        creator_discord_id="777",
    )

    assert sent is False
    assert writer.posts == []


def test_issue_channel_announcement_migrates_and_round_trips_discord_creator(tmp_path) -> None:
    db_path = tmp_path / "state.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE issue_channel_announcements (
                repo TEXT NOT NULL,
                issue_number INTEGER NOT NULL,
                channel_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                issue_title TEXT,
                author_github TEXT,
                assignee_github TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (repo, issue_number)
            )
            """
        )

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()

    storage.save_issue_channel_announcement(
        repo="repo",
        issue_number=48,
        channel_id="12345",
        message_id="9001",
        issue_title="Migration",
        author_github="alice",
        author_discord_id="777",
        assignee_github=None,
        status="open",
        created_at="2026-12-17T04:00:00+00:00",
    )

    tracked = storage.get_issue_channel_announcement("repo", 48)
    assert tracked is not None
    assert tracked["author_discord_id"] == "777"
