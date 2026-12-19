"""Issue creation workflow: pure business logic for creating GitHub issues from Discord."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

_ORG_NAME_RE = re.compile(r"^(?=.{1,39}$)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def _escape_discord_link_text(text: str) -> str:
    """Escape Markdown link metacharacters and newlines in embed link labels."""
    collapsed = " ".join(str(text).splitlines()).strip()
    return (
        collapsed.replace("\\", "\\\\")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("(", "\\(")
        .replace(")", "\\)")
    )


def _safe_issue_url(raw_url: Any, owner: str, repo: str, issue_number: Any) -> str:
    """Return a safe http(s) issue URL, falling back to the canonical GitHub URL."""
    fallback = f"https://github.com/{owner}/{repo}/issues/{issue_number}"
    if not isinstance(raw_url, str) or not raw_url.strip():
        return fallback
    candidate = raw_url.strip()
    try:
        parsed = urlparse(candidate)
        _ = parsed.port
    except ValueError:
        return fallback
    if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
        return candidate
    return fallback


def validate_issue_params(title: str, repo: str, org: str) -> tuple[bool, str]:
    """Validate parameters before creating an issue.
    
    Args:
        title: Issue title
        repo: Repository name
        org: Organization name
        
    Returns:
        Tuple of (is_valid, error_message). If valid, error_message is empty.
    """
    title = (title or "").strip()
    repo = (repo or "").strip()
    org = (org or "").strip()
    
    if not title:
        return False, "Issue title cannot be empty."
    
    if len(title) > 256:
        return False, f"Issue title is too long ({len(title)}/256 characters)."

    if not org:
        return False, "Organization name cannot be empty."

    if org in {".", ".."} or not _ORG_NAME_RE.match(org):
        return False, "Invalid organization name format."
    
    if not repo:
        return False, "Repository name cannot be empty."
        
    # Reject dot path segments and characters outside GitHub repo naming rules
    if repo in {".", ".."} or not _REPO_NAME_RE.match(repo):
        return False, "Invalid repository name format."
        
    return True, ""


def format_issue_creation_audit_context(
    owner: str,
    repo: str,
    issue_number: int,
    title: str,
    creator_github: str,
    creator_discord_id: str,
) -> dict[str, Any]:
    """Format context dict for audit logging when an issue is created.
    
    Args:
        owner: Repository owner
        repo: Repository name
        issue_number: GitHub issue number
        title: Issue title
        creator_github: GitHub username of the creator
        creator_discord_id: Discord user ID of the creator
        
    Returns:
        Dict suitable for the context field of an audit event.
    """
    return {
        "owner": owner,
        "repo": repo,
        "issue_number": issue_number,
        "title": title[:100],  # Truncate title for audit logs
        "github_user": creator_github,
        "creator_github": creator_github,
        "creator_discord_id": creator_discord_id,
        "action": "issue_created_from_discord",
    }


def build_issue_created_embed(
    issue_data: dict[str, Any],
    owner: str,
    repo: str,
    creator_github: str,
    creator_discord_id: str,
) -> dict[str, Any]:
    """Build a Discord embed dict for a successfully created issue.
    
    Args:
        issue_data: Response dict from GitHub API
        owner: Repository owner
        repo: Repository name
        creator_github: GitHub username of the creator
        creator_discord_id: Discord user ID of the creator
        
    Returns:
        Discord embed dict ready for discord.Embed.from_dict()
    """
    issue_number = issue_data.get("number", "?")
    raw_title = issue_data.get("title") or "Untitled"
    safe_title = _escape_discord_link_text(str(raw_title)[:100])
    issue_url = _safe_issue_url(issue_data.get("html_url"), owner, repo, issue_number)
    state = str(issue_data.get("state") or "open").title()
    
    # Format labels if present
    labels_str = "None"
    labels_list = issue_data.get("labels", [])
    if isinstance(labels_list, list) and labels_list:
        label_names = []
        for label in labels_list:
            raw_name = (
                label["name"]
                if isinstance(label, dict) and "name" in label
                else label
                if isinstance(label, str)
                else None
            )
            if raw_name:
                clean_name = str(raw_name).replace("`", "'")
                label_names.append(f"`{clean_name}`")
        if label_names:
            labels_str = ", ".join(label_names)
    
    embed_dict = {
        "title": "✅ Issue Created Successfully",
        "url": issue_url,
        "color": 0x10B981,  # Emerald green for success
        "fields": [
            {
                "name": "Repository",
                "value": f"[{owner}/{repo}](https://github.com/{owner}/{repo})",
                "inline": True,
            },
            {
                "name": "Issue",
                "value": f"[#{issue_number}: {safe_title}]({issue_url})",
                "inline": False,
            },
            {
                "name": "Creator",
                "value": f"<@{creator_discord_id}> ({creator_github})",
                "inline": True,
            },
            {
                "name": "Status",
                "value": state,
                "inline": True,
            },
        ],
    }
    
    # Add labels field if there are labels
    if labels_str != "None":
        if len(labels_str) > 1024:
            labels_str = labels_str[:1021] + "..."
        embed_dict["fields"].append({
            "name": "Labels",
            "value": labels_str,
            "inline": False,
        })
        
    return embed_dict
