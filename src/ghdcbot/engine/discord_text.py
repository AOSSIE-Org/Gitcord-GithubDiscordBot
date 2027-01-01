"""Shared helpers for safely rendering untrusted GitHub text in Discord."""

from __future__ import annotations

import re

_MENTION_RE = re.compile(r"@(everyone|here)", re.IGNORECASE)
_DISCORD_MARKDOWN_CHARS = ("\\", "`", "*", "_", "~", "|", ">", "[", "]", "(", ")")


def sanitize_discord_text(text: str, *, max_len: int | None = None) -> str:
    """Collapse newlines, escape Discord markdown, and neutralize mention tokens.

    Prevents unclosed backticks/bold/links from breaking surrounding embeds or
    bleeding across list items, and prevents ``@everyone`` / ``@here`` / ``<@…>`` /
    ``<#…>`` from rendering as active mentions or role pills.
    """
    collapsed = " ".join(str(text).splitlines()).strip()
    if max_len is not None:
        collapsed = collapsed[:max_len]
    for ch in _DISCORD_MARKDOWN_CHARS:
        collapsed = collapsed.replace(ch, f"\\{ch}")
    collapsed = _MENTION_RE.sub(lambda m: f"@\u200b{m.group(1)}", collapsed)
    for opener in ("<@", "<#"):
        collapsed = collapsed.replace(opener, opener[0] + "\u200b" + opener[1:])
    return collapsed
