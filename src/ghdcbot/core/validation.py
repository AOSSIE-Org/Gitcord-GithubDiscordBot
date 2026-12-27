"""Shared validation helpers for GitHub owner and repository path segments."""

from __future__ import annotations

import re

GITHUB_ORG_NAME_RE = re.compile(r"^(?=.{1,39}$)[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*$")
GITHUB_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def normalize_github_path_segment(value: object) -> str | None:
    """Return a validated single GitHub URL path segment, or None if invalid.

    Accepts stripped strings matching GitHub repository/login segment rules
    (ASCII letters, digits, underscores, dots, and hyphens) and rejects empty
    values, dot traversal segments (``"."``, ``".."``), slashes, query/fragment
    delimiters, whitespace, and percent-encoded characters.
    """
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned in {".", ".."}:
        return None
    if not GITHUB_REPO_NAME_RE.match(cleaned):
        return None
    return cleaned


def is_valid_github_repo_name(repo: object) -> bool:
    """Return True when ``repo`` is a single valid GitHub repository name."""
    return normalize_github_path_segment(repo) is not None
