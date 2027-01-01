"""Read-only duplicate detection for GitHub issues and pull requests.

Uses only Python stdlib (``difflib.SequenceMatcher``, token Jaccard overlap,
and linked-issue reference extraction) so it adds zero new dependencies and
never mutates GitHub state.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any

_DEFAULT_THRESHOLD = 0.35
_DEFAULT_LIMIT = 5
_MAX_LIMIT = 20
_MAX_BODY_CHARS = 500
_MAX_MESSAGE_CHARS = 1900

_STOP_WORDS = frozenset(
    {
        "a",
        "after",
        "also",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "before",
        "but",
        "by",
        "can",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "no",
        "not",
        "of",
        "on",
        "or",
        "should",
        "so",
        "than",
        "that",
        "the",
        "their",
        "then",
        "there",
        "they",
        "this",
        "to",
        "up",
        "use",
        "used",
        "using",
        "was",
        "we",
        "when",
        "will",
        "with",
        "you",
        "your",
    }
)

_LINKED_ISSUE_RE = re.compile(
    r"(?<![^\W_])(?:close|closes|closed|fix|fixes|fixed|resolve|resolves|resolved):?\s+"
    r"`?(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)"
    r"|https?://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)"
    r"|#(\d+))`?",
    re.IGNORECASE,
)
_NON_ALNUM_RE = re.compile(r"[\W_]+")
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DuplicateMatch:
    """A candidate PR or issue scored as a potential duplicate."""

    number: int
    title: str
    html_url: str
    kind: str  # "pr" or "issue"
    state: str
    score: float
    title_similarity: float
    body_similarity: float
    shared_issues: tuple[int, ...] = ()
    labeled_duplicate: bool = False


def clamp_duplicate_limit(limit: int | None = None) -> int:
    """Normalize the maximum number of duplicate matches to return."""
    raw = _DEFAULT_LIMIT if limit is None else int(limit)
    return max(1, min(raw, _MAX_LIMIT))


def is_pull_request(item: dict[str, Any]) -> bool:
    """Return True if a GitHub item dict represents a pull request."""
    if "pull_request" in item or ("head" in item and "base" in item):
        return True
    html_url = str(item.get("html_url") or "")
    return "/pull/" in html_url


def has_duplicate_label(item: dict[str, Any]) -> bool:
    """Return True if a GitHub item carries a ``duplicate`` label."""
    labels = item.get("labels")
    if not isinstance(labels, list):
        return False
    for label in labels:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name.strip().lower() == "duplicate":
            return True
    return False


def extract_referenced_issue_numbers(
    text: str | None,
    *,
    owner: str | None = None,
    repo: str | None = None,
) -> frozenset[int]:
    """Extract closing-keyword issue numbers (unqualified or matching owner/repo)."""
    if not isinstance(text, str) or not text:
        return frozenset()
    expected_repo = f"{owner}/{repo}".lower() if owner and repo else None
    found: set[int] = set()
    for match in _LINKED_ISSUE_RE.finditer(text):
        qual_repo, qual_num, url_repo, url_num, plain_num = match.groups()
        raw_num: str | None = None
        if plain_num is not None:
            raw_num = plain_num
        elif qual_repo is not None and qual_num is not None:
            if expected_repo and qual_repo.lower() == expected_repo:
                raw_num = qual_num
        elif url_repo is not None and url_num is not None:
            if expected_repo and url_repo.lower() == expected_repo:
                raw_num = url_num
        if raw_num is not None:
            try:
                found.add(int(raw_num))
            except ValueError:
                continue
    return frozenset(found)


def _normalize_text(text: Any) -> str:
    if not isinstance(text, str):
        return ""
    lowered = _NON_ALNUM_RE.sub(" ", text.lower())
    return _WHITESPACE_RE.sub(" ", lowered).strip()


def _truncate_body(body: Any, max_chars: int = _MAX_BODY_CHARS) -> str:
    if not isinstance(body, str):
        return ""
    return body[:max_chars]


def _tokenize(normalized: str) -> frozenset[str]:
    if not normalized:
        return frozenset()
    return frozenset(
        tok for tok in normalized.split() if len(tok) >= 2 and tok not in _STOP_WORDS
    )


def _jaccard_similarity(left: frozenset[str], right: frozenset[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def _text_similarity(
    left_norm: str,
    right_norm: str,
    *,
    seq_weight: float = 0.6,
    tok_weight: float = 0.4,
) -> float:
    if not left_norm or not right_norm:
        return 0.0
    seq_ratio = SequenceMatcher(None, left_norm, right_norm).ratio()
    tok_ratio = _jaccard_similarity(_tokenize(left_norm), _tokenize(right_norm))
    return seq_weight * seq_ratio + tok_weight * tok_ratio


def _suppress_discord_embed(url: str) -> str:
    text = (url or "").strip()
    if not text:
        return text
    if text.startswith("<") and text.endswith(">"):
        text = text[1:-1].strip()
    # Prevent angle brackets inside URLs from breaking out of <...> suppression.
    text = text.replace("<", "%3C").replace(">", "%3E")
    return f"<{text}>"


def _escape_markdown_title(title: str) -> str:
    cleaned = (
        title.replace("\\", "\\\\")
        .replace("[", "(")
        .replace("]", ")")
        .replace("\r", " ")
        .replace("\n", " ")
    )
    return _WHITESPACE_RE.sub(" ", cleaned).strip() or "Untitled"


def _coerce_number(raw: Any) -> int:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return 0


def score_duplicate_candidate(
    target: dict[str, Any],
    candidate: dict[str, Any],
    *,
    target_is_pr: bool | None = None,
    candidate_is_pr: bool | None = None,
    max_body_chars: int = _MAX_BODY_CHARS,
    owner: str | None = None,
    repo: str | None = None,
) -> DuplicateMatch:
    """Compute a deterministic duplicate similarity score between target and candidate."""
    t_is_pr = is_pull_request(target) if target_is_pr is None else target_is_pr
    c_is_pr = is_pull_request(candidate) if candidate_is_pr is None else candidate_is_pr

    target_title = _normalize_text(target.get("title"))
    candidate_title = _normalize_text(candidate.get("title"))
    title_sim = _text_similarity(target_title, candidate_title, seq_weight=0.6, tok_weight=0.4)

    target_body = _normalize_text(_truncate_body(target.get("body"), max_body_chars))
    candidate_body = _normalize_text(_truncate_body(candidate.get("body"), max_body_chars))
    body_sim = _text_similarity(target_body, candidate_body, seq_weight=0.5, tok_weight=0.5)

    if target_body and candidate_body:
        base_score = 0.65 * title_sim + 0.35 * body_sim
    else:
        base_score = title_sim

    shared_issues: tuple[int, ...] = ()
    if t_is_pr and c_is_pr:
        t_refs = extract_referenced_issue_numbers(
            f"{target.get('title') or ''}\n{target.get('body') or ''}",
            owner=owner,
            repo=repo,
        )
        c_refs = extract_referenced_issue_numbers(
            f"{candidate.get('title') or ''}\n{candidate.get('body') or ''}",
            owner=owner,
            repo=repo,
        )
        shared_issues = tuple(sorted(t_refs & c_refs))

    score = max(base_score, 0.85) if shared_issues else base_score
    score = max(0.0, min(1.0, score))

    return DuplicateMatch(
        number=_coerce_number(candidate.get("number")),
        title=str(candidate.get("title") or "Untitled").strip() or "Untitled",
        html_url=str(candidate.get("html_url") or "").strip(),
        kind="pr" if c_is_pr else "issue",
        state=str(candidate.get("state") or "open").strip().lower(),
        score=score,
        title_similarity=title_sim,
        body_similarity=body_sim,
        shared_issues=shared_issues,
        labeled_duplicate=has_duplicate_label(candidate),
    )


def find_duplicates(
    target: dict[str, Any],
    candidates: Iterable[dict[str, Any]],
    *,
    threshold: float = _DEFAULT_THRESHOLD,
    limit: int = _DEFAULT_LIMIT,
    max_body_chars: int = _MAX_BODY_CHARS,
    owner: str | None = None,
    repo: str | None = None,
) -> list[DuplicateMatch]:
    """Return top potential duplicate matches for ``target`` from ``candidates``."""
    target_number = target.get("number")
    target_is_pr = is_pull_request(target)
    clamped_limit = clamp_duplicate_limit(limit)

    seen: set[int] = set()
    matches: list[DuplicateMatch] = []

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        number = candidate.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        if number == target_number or number in seen:
            continue
        seen.add(number)

        match = score_duplicate_candidate(
            target,
            candidate,
            target_is_pr=target_is_pr,
            max_body_chars=max_body_chars,
            owner=owner,
            repo=repo,
        )
        if match.score >= threshold or match.shared_issues:
            matches.append(match)

    matches.sort(
        key=lambda m: (
            -round(m.score, 6),
            -len(m.shared_issues),
            -int(m.labeled_duplicate),
            m.number,
        )
    )
    return matches[:clamped_limit]


def _chunk_message_lines(lines: Sequence[str], max_chars: int = _MAX_MESSAGE_CHARS) -> list[str]:
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for raw_line in lines:
        line = (
            raw_line
            if len(raw_line) <= max_chars
            else (raw_line[: max_chars - 1] + "…" if max_chars > 1 else "…")
        )
        add_len = len(line) + (1 if current else 0)
        if current and current_len + add_len > max_chars:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += add_len
    if current:
        chunks.append("\n".join(current))
    return chunks or [""]


def format_duplicate_results(
    *,
    repo: str,
    org: str,
    target: dict[str, Any],
    matches: Sequence[DuplicateMatch],
    threshold: float = _DEFAULT_THRESHOLD,
    scan_truncated: bool = False,
    scan_limit: int = 100,
) -> list[str]:
    """Format duplicate detection results into Discord-safe message chunks."""
    number = target.get("number", "?")
    kind_label = "PR" if is_pull_request(target) else "Issue"
    title = _escape_markdown_title(str(target.get("title") or "Untitled"))
    default_path = "pull" if is_pull_request(target) else "issues"
    target_url = str(
        target.get("html_url") or f"https://github.com/{org}/{repo}/{default_path}/{number}"
    )

    header = (
        f"🔍 Duplicate check for {kind_label} "
        f"[#{number} {title}]({_suppress_discord_embed(target_url)}) in **{repo}**"
    )
    lines = [header]
    if has_duplicate_label(target):
        lines.append("🏷️ This item is already labeled `duplicate` on GitHub.")

    if not matches:
        pct = int(round(threshold * 100))
        lines.append("")
        if scan_truncated:
            ordering = "most recently updated" if is_pull_request(target) else "newest"
            lines.append(
                f"No likely duplicates found in the {scan_limit} {ordering} open "
                f"items (similarity threshold: {pct}%); older items were not scanned."
            )
        else:
            lines.append(f"No likely duplicates found (similarity threshold: {pct}%).")
        return _chunk_message_lines(lines)

    lines.append("")
    for idx, match in enumerate(matches, start=1):
        item_icon = "🔀 PR" if match.kind == "pr" else "🐛 Issue"
        item_path = "pull" if match.kind == "pr" else "issues"
        url = match.html_url or f"https://github.com/{org}/{repo}/{item_path}/{match.number}"
        safe_title = _escape_markdown_title(match.title)
        pct = int(round(match.score * 100))

        tags: list[str] = [f"{pct}% match"]
        if match.shared_issues:
            refs = ", ".join(f"#{n}" for n in match.shared_issues)
            tags.append(f"links {refs}")
        if match.labeled_duplicate:
            tags.append("🏷️ duplicate")

        lines.append(
            f"{idx}. {item_icon} [#{match.number} {safe_title}]({_suppress_discord_embed(url)}) "
            f"— {' · '.join(tags)}"
        )

    if scan_truncated:
        ordering = "most recently updated" if is_pull_request(target) else "newest"
        lines.append("")
        lines.append(
            f"⚠️ Scanned the {scan_limit} {ordering} open items; "
            "older items were not checked."
        )

    return _chunk_message_lines(lines)
