from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client

ERROR_USER_NOT_FOUND = "user_not_found"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_UNAVAILABLE = "unavailable"

_NOT_FOUND = "not_found"


@dataclass(frozen=True)
class VerificationMatch:
    found: bool
    location: str | None = None  # e.g. "bio", "gist:<id>", "gist:<id>:<filename>"
    error: str | None = None  # set when the check failed; None with found=False means code absent


class GitHubIdentityReader:
    """Read-only helper for Phase-1 identity verification.

    This adapter contains no decision logic; it only fetches public GitHub data
    (profile bio and public gists) and searches for a verification code.
    """

    def __init__(
        self, token: str | Callable[[], str], api_base: str = "https://api.github.com"
    ) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._token = token
        self._client = build_github_httpx_client(token, api_base=api_base, timeout=20.0)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "GitHubIdentityReader":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
        """Search for code in GitHub bio or public gists."""
        bio, bio_error = self._fetch_bio(github_user)
        if bio_error == _NOT_FOUND:
            return VerificationMatch(found=False, error=ERROR_USER_NOT_FOUND)
        if bio and code in bio:
            return VerificationMatch(found=True, location="bio")
        if bio_error == ERROR_RATE_LIMITED:
            return VerificationMatch(found=False, error=ERROR_RATE_LIMITED)

        match, gist_error = self._search_public_gists(github_user, code)
        if match is not None:
            return match

        return VerificationMatch(found=False, error=_worse(bio_error, gist_error))

    def _fetch_bio(self, github_user: str) -> tuple[str | None, str | None]:
        response, error = self._request("GET", f"/users/{github_user}", params={})
        if response is None or error is not None:
            return None, error
        bio = response.json().get("bio")
        return (bio if isinstance(bio, str) else None), None

    def _search_public_gists(
        self, github_user: str, code: str
    ) -> tuple[VerificationMatch | None, str | None]:
        """Return (match, error), where error is the worst failure seen while searching."""
        response, error = self._request(
            "GET", f"/users/{github_user}/gists", params={"per_page": 20, "page": 1}
        )
        if response is None or error is not None:
            return None, _public_error(error)

        gists = response.json()
        if not isinstance(gists, list):
            # valid JSON but not a list, so GitHub wasn't really checked
            return None, ERROR_UNAVAILABLE

        entries = gists[:20]
        candidates = [g for g in entries if isinstance(g, dict) and g.get("id")]

        # descriptions are already in the list response, so check them all before
        # fetching any gist files
        for gist in candidates:
            description = gist.get("description") or ""
            if isinstance(description, str) and code in description:
                location = f"gist:{gist['id']}:description"
                return VerificationMatch(found=True, location=location), None

        # entries we can't read mean part of the list was never checked
        worst: str | None = ERROR_UNAVAILABLE if len(candidates) < len(entries) else None
        for gist in candidates:
            gist_id = gist["id"]

            # Fetch gist details to get file raw URLs.
            gist_resp, gist_error = self._request("GET", f"/gists/{gist_id}", params={})
            if gist_resp is None or gist_error is not None:
                if gist_error == ERROR_RATE_LIMITED:
                    return None, ERROR_RATE_LIMITED  # every further request would fail too
                worst = _worse(worst, gist_error)
                continue
            files = gist_resp.json().get("files") or {}
            if not isinstance(files, dict):
                continue
            for filename, meta in files.items():
                if not isinstance(meta, dict):
                    continue
                raw_url = meta.get("raw_url")
                if not raw_url or not isinstance(raw_url, str):
                    continue
                contains, raw_error = self._raw_contains_code(raw_url, code)
                if contains:
                    location = f"gist:{gist_id}:{filename}"
                    return VerificationMatch(found=True, location=location), None
                if raw_error == ERROR_RATE_LIMITED:
                    return None, ERROR_RATE_LIMITED
                worst = _worse(worst, raw_error)
        return None, worst

    def _raw_contains_code(self, raw_url: str, code: str) -> tuple[bool, str | None]:
        # Absolute raw gist URLs must not use the authenticated API client.
        try:
            with httpx.Client(timeout=20.0) as raw_client:
                resp = raw_client.get(raw_url, headers={"Accept": "text/plain"})
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub raw fetch failed", extra={"url": raw_url, "error": str(exc)})
            return False, ERROR_UNAVAILABLE
        if resp.status_code != 200:
            return False, _public_error(_classify(resp))
        return code in resp.text, None

    def _request(
        self, method: str, path: str, params: dict | None = None
    ) -> tuple[httpx.Response | None, str | None]:
        """Return (response, error); error is None only for a 200 response."""
        try:
            response = self._client.request(method, path, params=params)
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub identity request failed", extra={"path": path, "error": str(exc)})
            return None, ERROR_UNAVAILABLE
        error = _classify(response)
        if error is not None:
            self._logger.warning(
                "GitHub identity request denied",
                extra={"path": path, "status_code": response.status_code, "error": error},
            )
        return response, error


def _classify(response: httpx.Response) -> str | None:
    """Return None for 200, else _NOT_FOUND, ERROR_RATE_LIMITED or ERROR_UNAVAILABLE."""
    status = response.status_code
    if status == 200:
        return None
    if status == 404:
        return _NOT_FOUND
    if status == 429:
        return ERROR_RATE_LIMITED
    if status == 403:
        # GitHub throttles with 403 plus an exhausted quota, retry-after, or a rate-limit
        # message; any other 403 is a permissions problem.
        headers = response.headers
        if headers.get("x-ratelimit-remaining") == "0" or "retry-after" in headers:
            return ERROR_RATE_LIMITED
        if "rate limit" in response.text.lower():
            return ERROR_RATE_LIMITED
    return ERROR_UNAVAILABLE


def _public_error(error: str | None) -> str | None:
    """Drop the per-request 404 marker: only the /users lookup treats it as an error."""
    return None if error == _NOT_FOUND else error


def _worse(first: str | None, second: str | None) -> str | None:
    """Return the more actionable error (rate limited beats unavailable)."""
    first, second = _public_error(first), _public_error(second)
    if ERROR_RATE_LIMITED in (first, second):
        return ERROR_RATE_LIMITED
    return first or second
