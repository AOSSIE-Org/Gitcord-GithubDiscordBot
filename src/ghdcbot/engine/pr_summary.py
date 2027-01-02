"""PR summarizer: 3-bullet plain-English PR summary with optional AI + offline fallback."""

from __future__ import annotations

import logging
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any

import discord
import httpx

from ghdcbot.engine.notifications import _sanitize_discord_title

logger = logging.getLogger(__name__)

_MAX_BODY_CHARS = 2500
_MAX_DIFF_CHARS = 6000
_MAX_BULLET_CHARS = 280
_AI_TIMEOUT_SECONDS = 15.0

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)


@dataclass(frozen=True)
class PRSummary:
    """Structured 3-bullet summary for a pull request."""

    repo: str
    number: int
    title: str
    author: str
    html_url: str
    state: str
    bullets: tuple[str, str, str]
    source: str  # "gemini" | "openai" | "heuristic"
    files_changed: int
    additions: int
    deletions: int


def _sanitize_text(text: str, *, max_len: int = _MAX_BULLET_CHARS) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    for mention in ("@everyone", "@here"):
        cleaned = cleaned.replace(mention, mention[0] + "\u200b" + mention[1:])
    for opener in ("<@", "<#"):
        cleaned = cleaned.replace(opener, opener[0] + "\u200b" + opener[1:])
    return cleaned


def _extract_body_gist(body: str) -> str:
    """Extract the first meaningful plain-English sentence(s) from a PR description."""
    text = _HTML_COMMENT_RE.sub(" ", body or "")
    text = _CODE_FENCE_RE.sub(" ", text)
    text = _MD_LINK_RE.sub(r"\1", text)
    lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#") or line.startswith("---"):
            continue
        if line.startswith(("- [ ]", "- [x]", "- [X]", "* [ ]", "* [x]")):
            continue
        line = line.lstrip("-*> ").strip()
        if line:
            lines.append(line)
        if sum(len(x) for x in lines) >= 220:
            break
    joined = " ".join(lines)
    if not joined:
        return ""
    return _sanitize_text(joined, max_len=240)


def _summarize_areas(files: list[dict]) -> list[str]:
    areas: Counter[str] = Counter()
    for f in files:
        filename = str(f.get("filename") or "").strip()
        if not filename:
            continue
        parts = filename.split("/")
        if len(parts) >= 3 and parts[0] == "src":
            area = "/".join(parts[:3])
        elif len(parts) >= 2:
            area = "/".join(parts[:2])
        else:
            area = parts[0]
        areas[area] += 1
    return [area for area, _ in areas.most_common(3)]


def _build_heuristic_bullets(pr: dict, files: list[dict]) -> tuple[str, str, str]:
    title = _sanitize_text(str(pr.get("title") or "Untitled"), max_len=140)
    files_changed = int(pr.get("changed_files") or len(files) or 0)
    additions = int(pr.get("additions") or sum(int(f.get("additions") or 0) for f in files))
    deletions = int(pr.get("deletions") or sum(int(f.get("deletions") or 0) for f in files))

    areas = _summarize_areas(files)
    area_str = f" touching {', '.join(f'`{a}`' for a in areas)}" if areas else ""
    bullet_1 = (
        f"**What changed:** {title} ({files_changed} file{'s' if files_changed != 1 else ''}, "
        f"+{additions}/-{deletions}{area_str})."
    )

    body_gist = _extract_body_gist(str(pr.get("body") or ""))
    if body_gist:
        bullet_2 = f"**Context:** {body_gist}"
    else:
        bullet_2 = (
            "**Context:** No PR description provided; "
            "intent is inferred from the title and diff."
        )

    filenames = [str(f.get("filename") or "") for f in files]
    has_tests = any("test" in name.lower() for name in filenames)
    has_config = any(
        name.endswith((".yml", ".yaml", ".toml", ".json", ".env.example"))
        for name in filenames
    )
    focus_notes: list[str] = []
    if additions + deletions > 500:
        focus_notes.append("large diff (>500 lines) — review module by module")
    elif additions + deletions > 0 and additions + deletions <= 80:
        focus_notes.append("small, focused diff")
    if has_tests:
        focus_notes.append("includes test updates")
    elif files:
        focus_notes.append("no test files changed — verify test coverage")
    if has_config:
        focus_notes.append("touches config/workflow files")
    if pr.get("draft"):
        focus_notes.append("currently marked Draft")
    if pr.get("mergeable") is False:
        focus_notes.append("has merge conflicts")
    if not focus_notes:
        focus_notes.append("check edge cases and backwards compatibility")

    bullet_3 = f"**Reviewer focus:** {'; '.join(focus_notes).capitalize()}."
    return (
        _sanitize_text(bullet_1),
        _sanitize_text(bullet_2),
        _sanitize_text(bullet_3),
    )


def _build_ai_prompt(pr: dict, files: list[dict]) -> str:
    title = str(pr.get("title") or "Untitled")
    body = str(pr.get("body") or "")[:_MAX_BODY_CHARS]
    file_lines: list[str] = []
    diff_budget = _MAX_DIFF_CHARS
    for f in files[:25]:
        name = str(f.get("filename") or "")
        adds = f.get("additions", 0)
        dels = f.get("deletions", 0)
        file_lines.append(f"- {name} (+{adds}/-{dels})")
        patch = str(f.get("patch") or "")
        if patch and diff_budget > 0:
            snippet = patch[: min(len(patch), 600, diff_budget)]
            file_lines.append(snippet)
            diff_budget -= len(snippet)

    return (
        "Summarize this GitHub Pull Request in EXACTLY 3 concise, plain-English bullet points "
        "for a code reviewer in Discord:\n"
        "1. What changed\n"
        "2. Why / context\n"
        "3. What reviewers should focus on\n\n"
        "Return ONLY 3 lines, each starting with '- '. Keep each bullet under 240 characters.\n\n"
        f"Title: {title}\n"
        f"Description:\n{body}\n\n"
        f"Changed files & diff snippets:\n" + "\n".join(file_lines)
    )


def _parse_three_bullets(raw: str) -> tuple[str, str, str] | None:
    bullets: list[str] = []
    for line in (raw or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("- ", "* ", "• ")):
            cleaned = stripped[2:].strip()
        elif len(stripped) > 2 and stripped[0].isdigit() and stripped[1] in (".", ")"):
            cleaned = stripped[2:].strip()
        else:
            continue
        if cleaned:
            bullets.append(_sanitize_text(cleaned))
        if len(bullets) == 3:
            return (bullets[0], bullets[1], bullets[2])
    return None


def _try_gemini_summary(prompt: str) -> tuple[str, str, str] | None:
    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    if not api_key:
        return None
    model = (os.getenv("GITCORD_AI_MODEL") or "gemini-2.5-flash").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        with httpx.Client(timeout=_AI_TIMEOUT_SECONDS) as client:
            resp = client.post(
                url,
                params={"key": api_key},
                json={"contents": [{"parts": [{"text": prompt}]}]},
            )
        if resp.status_code != 200:
            logger.debug("Gemini summary request failed: status=%s", resp.status_code)
            return None
        data = resp.json()
        candidates = data.get("candidates") or []
        parts = ((candidates[0].get("content") or {}).get("parts") or []) if candidates else []
        text = str(parts[0].get("text") or "") if parts else ""
        return _parse_three_bullets(text)
    except Exception:
        logger.debug("Gemini summary failed; falling back to heuristic", exc_info=True)
        return None


def _try_openai_summary(prompt: str) -> tuple[str, str, str] | None:
    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return None
    model = (os.getenv("GITCORD_AI_MODEL") or "gpt-4o-mini").strip()
    base_url = (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    try:
        with httpx.Client(timeout=_AI_TIMEOUT_SECONDS) as client:
            resp = client.post(
                f"{base_url}/chat/completions",
                headers={"Authorization": f"Bearer {api_key}"},
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.2,
                },
            )
        if resp.status_code != 200:
            logger.debug("OpenAI summary request failed: status=%s", resp.status_code)
            return None
        data = resp.json()
        choices = data.get("choices") or []
        text = str((choices[0].get("message") or {}).get("content") or "") if choices else ""
        return _parse_three_bullets(text)
    except Exception:
        logger.debug("OpenAI summary failed; falling back to heuristic", exc_info=True)
        return None


def summarize_pull_request(
    github_adapter: Any,
    owner: str,
    repo: str,
    pr_number: int,
) -> PRSummary | None:
    """Fetch PR metadata + files and build a 3-bullet plain-English summary."""
    get_pr = getattr(github_adapter, "get_pull_request", None)
    if not callable(get_pr):
        return None
    pr = get_pr(owner, repo, pr_number)
    if not pr:
        return None

    files: list[dict] = []
    get_files = getattr(github_adapter, "get_pull_request_files", None)
    if callable(get_files):
        try:
            fetched_files = get_files(owner, repo, pr_number)
            if isinstance(fetched_files, list):
                files = fetched_files
        except Exception:
            logger.debug("Failed to fetch PR files for summary", exc_info=True)

    prompt = _build_ai_prompt(pr, files)
    source = "heuristic"
    bullets = _try_gemini_summary(prompt)
    if bullets is not None:
        source = "gemini"
    else:
        bullets = _try_openai_summary(prompt)
        if bullets is not None:
            source = "openai"
        else:
            bullets = _build_heuristic_bullets(pr, files)

    user = pr.get("user") or {}
    pr_state = str(pr.get("state") or "open").strip().lower()
    if pr.get("merged") or pr.get("merged_at"):
        state = "merged"
    elif pr_state == "closed":
        state = "closed"
    elif pr.get("draft"):
        state = "draft"
    else:
        state = "open"

    return PRSummary(
        repo=repo,
        number=pr_number,
        title=_sanitize_discord_title(str(pr.get("title") or "Untitled").strip()),
        author=str(user.get("login") or "unknown"),
        html_url=str(pr.get("html_url") or f"https://github.com/{owner}/{repo}/pull/{pr_number}"),
        state=state,
        bullets=bullets,
        source=source,
        files_changed=int(pr.get("changed_files") or len(files) or 0),
        additions=int(pr.get("additions") or sum(int(f.get("additions") or 0) for f in files)),
        deletions=int(pr.get("deletions") or sum(int(f.get("deletions") or 0) for f in files)),
    )


def build_pr_summary_embed(summary: PRSummary, org: str) -> discord.Embed:
    """Build a Discord embed presenting the 3-bullet PR summary."""
    color_map = {"open": 0x2F81F7, "merged": 0x8250DF, "closed": 0xCF222E, "draft": 0x6E7781}
    desc = "\n".join(f"• {b}" for b in summary.bullets)
    embed = discord.Embed(
        title=f"📝 PR Summary: {summary.repo}#{summary.number}",
        url=summary.html_url or None,
        description=f"**{summary.title}**\n\n{desc}",
        color=color_map.get(summary.state, 0x2F81F7),
    )
    embed.set_author(name=f"{org}/{summary.repo}", url=f"https://github.com/{org}/{summary.repo}")
    embed.add_field(name="👤 Author", value=f"`@{summary.author}`", inline=True)
    embed.add_field(name="State", value=f"`{summary.state.capitalize()}`", inline=True)
    embed.add_field(
        name="Diff",
        value=f"`{summary.files_changed} files` (`+{summary.additions}/-{summary.deletions}`)",
        inline=True,
    )
    mode_label = "AI summary" if summary.source in {"gemini", "openai"} else "Offline summary"
    embed.set_footer(text=f"Gitcord • {mode_label} ({summary.source})")
    return embed


def format_pr_summary_text(summary: PRSummary) -> str:
    """Plain-text fallback for PR summary when embed delivery fails."""
    lines = [
        f"📝 **PR Summary: {summary.repo}#{summary.number}** — {summary.title}",
        f"👤 `@{summary.author}` • `{summary.state.capitalize()}` • "
        f"`{summary.files_changed} files (+{summary.additions}/-{summary.deletions})`",
        "",
        *[f"• {b}" for b in summary.bullets],
    ]
    if summary.html_url:
        lines.extend(["", f"🔗 <{summary.html_url}>"])
    return "\n".join(lines)
