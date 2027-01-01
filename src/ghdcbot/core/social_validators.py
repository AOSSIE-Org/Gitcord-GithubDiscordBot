"""
Social Profile Validators

Validators for different social media platforms with normalization
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from unicodedata import category
from urllib.parse import ParseResult, urlparse, urlsplit

from ghdcbot.core.social_models import (
    LinkedInProfile,
    XProfile,
    parse_linkedin_profile_url,
)

# Public DNS domain (>=2 labels, >=2-char TLD ending alnum, no userinfo/path/Markdown chars).
_DOMAIN_NAME_RE = re.compile(
    r"^(?=.{3,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z][A-Za-z0-9-]{0,61}[A-Za-z0-9]$"
)
_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*:(?!\d)")
_BLUESKY_DID_RE = re.compile(
    r"^(?=.{1,2048}$)did:[a-z]+:[A-Za-z0-9._:%-]*[A-Za-z0-9._-]$"
)
_MASTODON_USERNAME_RE = re.compile(r"^[A-Za-z0-9_](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9_])?$")


def _parse_http_url(url: str, *, label: str) -> ParseResult:
    """Parse a profile URL and enforce http(s), valid port, and no control/userinfo/params."""
    if any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or category(ch) == "Cc"
        for ch in url
    ):
        raise ValueError(f"{label} profile URL contains control characters")

    try:
        parsed = urlparse(url)
        split = urlsplit(url)
    except ValueError:
        raise ValueError(f"{label} profile URL is malformed") from None

    if (parsed.scheme or "").lower() not in {"http", "https"}:
        raise ValueError(f"{label} profile URL must use http or https scheme")

    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} profile URL must not include userinfo")

    if parsed.params or ";" in split.path:
        raise ValueError(f"{label} profile URL must not include path parameters")

    try:
        _ = parsed.port
    except ValueError:
        raise ValueError(f"{label} profile URL has an invalid port") from None

    return parsed


class PlatformValidator(ABC):
    """Base class for platform-specific validators"""
    
    @abstractmethod
    def validate(self, input_value: str) -> dict:
        """
        Validate and normalize user input for this platform
        
        Args:
            input_value: Raw user input (URL, handle, username, etc.)
            
        Returns:
            dict with 'normalized' (internal identifier) and 'display' (user-friendly)
            
        Raises:
            ValueError: If input is invalid
        """
        pass


class XProfileValidator(PlatformValidator):
    """Validator for X/Twitter profiles"""
    @staticmethod
    def _extract_username(input_value: str) -> str:
        """Extract username from various X input formats"""
        if any(
            ord(char) < 32 or ord(char) == 127 or category(char) == "Cc"
            for char in input_value
        ):
            raise ValueError("X profile input contains control characters")

        value = input_value.strip()

        # Remove @mention prefix if present
        if value.startswith("@"):
            value = value[1:]
        
        url_candidate = value
        lowered = value.lower()
        if "://" not in url_candidate and lowered.startswith(
            ("x.com/", "twitter.com/", "www.x.com/", "www.twitter.com/")
        ):
            url_candidate = f"https://{url_candidate}"

        if "://" in url_candidate:
            parsed = _parse_http_url(url_candidate, label="X")
            host = (parsed.hostname or "").lower()
            if parsed.username is not None or parsed.password is not None:
                raise ValueError("X profile URL must not contain username or password")
            _ = parsed.port
            scheme = (parsed.scheme or "").lower()
            if scheme not in ("http", "https"):
                raise ValueError("X profile URL must use http or https scheme")
            host = (parsed.hostname or "").lower()
            if ";" in urlsplit(url_candidate).path:
                raise ValueError("X profile URL must not contain path parameters")
            if host.startswith("www."):
                host = host[4:]
            if host in {"x.com", "twitter.com"}:
                profile_path = parsed.path.strip("/")
                if not profile_path or "/" in profile_path:
                    raise ValueError("Could not extract username from URL")
                username = profile_path
                if username:
                    return username
                raise ValueError("Could not extract username from URL")
        
        # Direct username
        return value
    
    def validate(self, input_value: str) -> dict:
        """
        Accept:
        - https://x.com/username
        - https://twitter.com/username
        - @username
        - username
        
        Returns normalized username and display URL
        """
        username = self._extract_username(input_value)
        
        # Validate username format
        if not username or len(username) < 1 or len(username) > 15:
            raise ValueError("X username must be 1-15 characters")
        
        if not username.isascii() or not all(c.isalnum() or c == "_" for c in username):
            raise ValueError("X username can only contain letters, numbers, and underscores")
        
        # Create profile object to trigger Pydantic validation
        profile = XProfile(username=username)
        
        return {
            "normalized": profile.username,  # lowercase username
            "display": profile.display_url(),
            "platform": "x",
        }


class LinkedInProfileValidator(PlatformValidator):
    """Validator for LinkedIn profiles.

    All parsing rules live in ghdcbot.core.social_models.parse_linkedin_profile_url
    so the validator and the LinkedInProfile model can never disagree.
    """

    @staticmethod
    def _normalize_url(url: str) -> str:
        """Canonicalize a LinkedIn profile URL to https://linkedin.com/in/<id>."""
        return parse_linkedin_profile_url(url)[0]

    @staticmethod
    def _extract_profile_id(url: str) -> str:
        """Extract the profile ID from a LinkedIn profile URL (host is validated too)."""
        return parse_linkedin_profile_url(url)[1]

    def validate(self, input_value: str) -> dict:
        """
        Accept:
        - https://linkedin.com/in/profile-id
        - https://www.linkedin.com/in/profile-id (also m. and regional uk., in., ...)
        - http://linkedin.com/in/profile-id
        - linkedin.com/in/profile-id

        Reject anything that is not a LinkedIn host (including lookalike
        domains such as linkedin.com.attacker.com or fake-linkedin.com), any
        non-http(s) scheme, and profile IDs containing characters that could
        be rendered as Markdown or a link in Discord embeds.

        Returns normalized URL and profile ID
        """
        url, profile_id = parse_linkedin_profile_url(input_value)

        # Create profile object to trigger Pydantic validation
        profile = LinkedInProfile(profile_url=url, profile_id=profile_id)

        return {
            "normalized": profile.profile_url,  # Full URL as identifier
            "display": profile.profile_url,
            "platform": "linkedin",
        }


class BlueskyProfileValidator(PlatformValidator):
    """Validator for Bluesky profiles."""

    @staticmethod
    def _extract_handle(input_value: str) -> str:
        """Extract and validate a Bluesky handle or DID from handle or bsky.app URL input."""
        value = input_value.strip().removeprefix("@")
        if not value:
            raise ValueError("Bluesky handle cannot be empty")

        lowered = value.lower()
        if lowered.startswith("did:"):
            return value

        url_candidate = value
        if "://" not in url_candidate and lowered.startswith(
            ("bsky.app/", "www.bsky.app/", "bsky.app:", "www.bsky.app:")
        ):
            url_candidate = f"https://{url_candidate}"

        if "://" in url_candidate or _SCHEME_PREFIX_RE.match(url_candidate):
            parsed = _parse_http_url(url_candidate, label="Bluesky")
            host = (parsed.hostname or "").lower().removeprefix("www.")
            if host != "bsky.app":
                raise ValueError("Only Bluesky profile URLs on bsky.app are supported")

            normalized_path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
            if not normalized_path.lower().startswith("/profile/"):
                raise ValueError("Only Bluesky profile URLs (bsky.app/profile/...) are supported")
            handle_part = normalized_path[len("/profile/") :]
            if not handle_part or "/" in handle_part:
                raise ValueError("Only Bluesky profile URLs (bsky.app/profile/...) are supported")
            return handle_part

        return value

    def validate(self, input_value: str) -> dict:
        """
        Accept:
        - https://bsky.app/profile/handle (or www.bsky.app / bare domain)
        - handle (ATProto domain handle or DID)
        - @handle
        """
        handle = self._extract_handle(input_value)

        if handle.lower().startswith("did:"):
            if not _BLUESKY_DID_RE.fullmatch(handle):
                raise ValueError("Invalid Bluesky DID format")
        elif not _DOMAIN_NAME_RE.fullmatch(handle):
            raise ValueError("Invalid Bluesky handle format")

        return {
            "normalized": handle,
            "display": f"https://bsky.app/profile/{handle}",
            "platform": "bluesky",
        }


class MastodonProfileValidator(PlatformValidator):
    """Validator for Mastodon profiles."""

    def validate(self, input_value: str) -> dict:
        """
        Accept:
        - https://mastodon.social/@username
        - @username@instance.social
        """
        value = input_value.strip()
        if not value:
            raise ValueError("Mastodon handle cannot be empty")

        if "://" in value or _SCHEME_PREFIX_RE.match(value):
            parsed = _parse_http_url(value, label="Mastodon")
            if parsed.port is not None:
                raise ValueError("Mastodon profile URL must not include a port")
            instance = (parsed.hostname or "").lower()
            if not _DOMAIN_NAME_RE.fullmatch(instance):
                raise ValueError("Invalid Mastodon instance domain")

            normalized_path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
            if not normalized_path.startswith("/@") or "/" in normalized_path[2:]:
                raise ValueError("Invalid Mastodon URL format")
            username = normalized_path[2:]
        else:
            if not value.startswith("@"):
                raise ValueError("Mastodon handle should be @username@instance")
            parts = value[1:].split("@")
            if len(parts) != 2:
                raise ValueError("Mastodon handle must be in @username@instance format")
            username, instance_raw = parts
            instance = instance_raw.lower()
            if not _DOMAIN_NAME_RE.fullmatch(instance):
                raise ValueError("Invalid Mastodon instance domain")

        if not _MASTODON_USERNAME_RE.fullmatch(username) or ".." in username:
            raise ValueError("Invalid Mastodon username")

        handle = f"{username}@{instance}"
        return {
            "normalized": handle,
            "display": f"Mastodon: {handle}",
            "platform": "mastodon",
        }


# Validator registry for extensibility
SOCIAL_VALIDATORS: dict[str, type[PlatformValidator]] = {
    "x": XProfileValidator,
    "twitter": XProfileValidator,  # Alias for backward compatibility
    "linkedin": LinkedInProfileValidator,
    "bluesky": BlueskyProfileValidator,
    "mastodon": MastodonProfileValidator,
}


def get_validator(platform: str) -> PlatformValidator:
    """Get validator instance for a platform"""
    platform_lower = platform.lower()
    validator_class = SOCIAL_VALIDATORS.get(platform_lower)
    if not validator_class:
        raise ValueError(
            f"Unknown platform: {platform}. "
            f"Supported: {', '.join(SOCIAL_VALIDATORS.keys())}"
        )
    return validator_class()
