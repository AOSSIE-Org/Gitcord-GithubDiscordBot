"""Rank recent issues using explicit skills, without fetching contributor data."""

import re

from ghdcbot.engine.issue_list import filter_open_issues

CANDIDATE_LIMIT = 50


def parse_skills(value: str) -> list[str]:
    """Keep distinct comma-separated skills, including phrases and names like C++."""
    terms = dict.fromkeys(" ".join(part.casefold().split()) for part in value.split(","))
    return [term for term in terms if any(c.isalnum() for c in term)]


def rank_issues(items: list[dict], skills: list[str]) -> list[tuple[int, str, list[str]]]:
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
    return [result for _, result in ranked[:5]]
