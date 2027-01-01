"""Rank issues by skill and flag possible ongoing work."""

import re
from datetime import datetime, timedelta
from typing import Literal

from ghdcbot.engine.issue_list import filter_open_issues

CANDIDATE_LIMIT = 50
ExperienceLevel = Literal["beginner", "intermediate", "advanced"]
_LEVEL_LABELS = {
    "beginner": {"beginner", "easy", "good first issue"},
    "intermediate": {"intermediate", "medium"},
    "advanced": {"advanced", "hard"},
}


def parse_skills(value: str) -> list[str]:
    """Keep distinct comma-separated skills, including phrases and names like C++."""
    terms = dict.fromkeys(" ".join(part.casefold().split()) for part in value.split(","))
    return [term for term in terms if any(c.isalnum() for c in term)]


def rank_issues(
    items: list[dict],
    skills: list[str],
    *,
    level: ExperienceLevel | None = None,
    limit: int = 5,
) -> list[tuple[int, str, list[str]]]:
    """Prefer more matching skills, then title/label hits, preserving recency on ties."""
    patterns = {term: re.compile(r"(?<!\w)" + re.escape(term) + r"(?![\w+#])") for term in skills}
    ranked = []
    for issue in filter_open_issues(items, limit=CANDIDATE_LIMIT):
        if issue.get("assignee") or issue.get("assignees"):
            continue
        number = issue.get("number")
        title = " ".join(str(issue.get("title") or "").split())
        if type(number) is not int or number <= 0 or not title:
            continue
        labels = [
            str(label.get("name") or "") if isinstance(label, dict) else str(label)
            for label in issue.get("labels") or []
        ]
        if level is not None and not any(
            label.strip().casefold() in _LEVEL_LABELS[level] for label in labels
        ):
            continue
        headline = "\n".join([title, *labels]).casefold()
        body = str(issue.get("body") or "").casefold()
        primary = [term for term, pattern in patterns.items() if pattern.search(headline)]
        matches = primary + [
            term
            for term, pattern in patterns.items()
            if term not in primary and pattern.search(body)
        ]
        if matches:
            ranked.append(((len(matches), len(primary)), (number, title, matches)))
    ranked.sort(key=lambda row: row[0], reverse=True)
    return [result for _, result in ranked[:limit]]


_WORK_STATEMENT = re.compile(
    r"^(?:i(?:'m| am) (?:currently )?working on (?:this|it)"
    r"|i(?:'ll| will) (?:work on this|(?:open|submit|raise) a (?:pr|pull request)))"
    r"(?: issue)?(?: shortly| soon)?[.!]*$"
)


def has_recent_work_claim(comments: list[dict], now: datetime) -> bool:
    """Check each user's latest comment for a direct statement in the past seven days."""
    seen = set()
    # The GitHub comments connection is ordered oldest to newest.
    for comment in reversed(comments):
        if not isinstance(comment, dict):
            continue
        author = comment.get("author")
        if not isinstance(author, dict) or author.get("__typename") != "User":
            continue
        login = author.get("login")
        if not isinstance(login, str) or not login or login.casefold() in seen:
            continue
        seen.add(login.casefold())
        body = comment.get("body")
        stamp = comment.get("createdAt")
        if not isinstance(body, str) or len(body) > 300 or not isinstance(stamp, str):
            continue
        try:
            created = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if created.tzinfo is None or not now - timedelta(days=7) <= created <= now:
            continue
        text = " ".join(body.casefold().replace("’", "'").split())
        if _WORK_STATEMENT.fullmatch(text):
            return True
    return False
