from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client

# Failure kinds reported by the identity adapter. These are distinct from a
# successful lookup in which the verification code is simply absent.
ERROR_USER_NOT_FOUND = "user_not_found"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_UNAVAILABLE = "unavailable"

class GitHubIdentityError(Exception):
    """GitHub could not be checked (as opposed to "checked, code not present")."""

    def __init__(self, kind: str, detail: str = "") -> None:
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


@dataclass(frozen=True)
class VerificationMatch:
    found: bool
    location: str | None = None  # e.g. "bio", "gist:<id>", "gist:<id>:<filename>"
    error: str | None = None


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

    def __enter__(self) -> GitHubIdentityReader:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
        """Search for code in GitHub bio or public gists.

        Returns ``found=True`` on a match, ``found=False`` with ``error=None`` when
        GitHub was fully checked and the code is absent, and ``found=False`` with
        ``error`` set when the check could not be completed.
        """
        try:
            bio = self._fetch_bio(github_user)
            if bio and code in bio:
                return VerificationMatch(found=True, location="bio")
            return self._search_public_gists(github_user, code)
        except GitHubIdentityError as exc:
            self._logger.warning(
                "GitHub identity verification could not be completed",
                extra={"github_user": github_user, "error": exc.kind, "detail": str(exc)},
            )
            return VerificationMatch(found=False, location=None, error=exc.kind)

    def _fetch_bio(self, github_user: str) -> str | None:
        data = self._get_json(f"/users/{github_user}", params={})
        bio = data.get("bio") if isinstance(data, dict) else None
        return bio if isinstance(bio, str) else None

    def _search_public_gists(self, github_user: str, code: str) -> VerificationMatch:
        gists = self._get_json(f"/users/{github_user}/gists", params={"per_page": 20, "page": 1})
        if not isinstance(gists, list):
            return VerificationMatch(found=False, location=None)

        # A failure on one gist must not be reported as "code not found" if no other
        # gist matches, because that gist was never actually searched.
        incomplete: GitHubIdentityError | None = None
        for gist in gists[:20]:
            gist_id = gist.get("id")
            if not gist_id:
                continue
            description = gist.get("description") or ""
            if isinstance(description, str) and code in description:
                return VerificationMatch(found=True, location=f"gist:{gist_id}:description")

            try:
                gist_data = self._get_json(f"/gists/{gist_id}", params={}, missing_ok=True)
                files = (gist_data.get("files") if isinstance(gist_data, dict) else None) or {}
                if not isinstance(files, dict):
                    continue
                for filename, meta in files.items():
                    if not isinstance(meta, dict):
                        continue
                    raw_url = meta.get("raw_url")
                    if not raw_url or not isinstance(raw_url, str):
                        continue
                    if self._raw_contains_code(raw_url, code):
                        return VerificationMatch(found=True, location=f"gist:{gist_id}:{filename}")
            except GitHubIdentityError as exc:
                if exc.kind == ERROR_RATE_LIMITED:
                    # Every further request would be refused too; stop here.
                    raise
                incomplete = incomplete or exc

        if incomplete is not None:
            raise incomplete
        return VerificationMatch(found=False, location=None)

    def _get_json(self, path: str, params: dict | None = None, *, missing_ok: bool = False) -> Any:
        """GET ``path`` and return decoded JSON, or raise GitHubIdentityError.

        ``missing_ok`` returns None on 404 (used for gists deleted mid-scan);
        otherwise a 404 means the GitHub user does not exist.
        """
        response = self._request("GET", path, params=params)
        status = response.status_code
        if status == 200:
            try:
                return response.json()
            except ValueError as exc:
                raise GitHubIdentityError(ERROR_UNAVAILABLE, f"invalid JSON from {path}") from exc
        if status == 404:
            if missing_ok:
                return None
            raise GitHubIdentityError(ERROR_USER_NOT_FOUND, f"404 for {path}")
        if status in {403, 429}:
            raise GitHubIdentityError(ERROR_RATE_LIMITED, f"{status} for {path}")
        raise GitHubIdentityError(ERROR_UNAVAILABLE, f"HTTP {status} for {path}")

    def _raw_contains_code(self, raw_url: str, code: str) -> bool:
        # Absolute raw gist URLs must not use the authenticated API client.
        try:
            with httpx.Client(timeout=20.0) as raw_client:
                resp = raw_client.get(raw_url, headers={"Accept": "text/plain"})
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub raw fetch failed", extra={"url": raw_url, "error": str(exc)})
            raise GitHubIdentityError(ERROR_UNAVAILABLE, f"raw fetch failed: {exc}") from exc
        if resp.status_code == 404:
            return False  # file removed since the gist was listed
        if resp.status_code == 429:
            raise GitHubIdentityError(ERROR_RATE_LIMITED, "429 for raw gist file")
        if resp.status_code != 200:
            raise GitHubIdentityError(ERROR_UNAVAILABLE, f"HTTP {resp.status_code} for raw gist file")
        # Keep this simple; searching is deterministic.
        return code in resp.text

    def _request(self, method: str, path: str, params: dict | None = None) -> httpx.Response:
        """Perform a request; network failures raise GitHubIdentityError(unavailable)."""
        try:
            response = self._client.request(method, path, params=params)
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub identity request failed", extra={"path": path, "error": str(exc)})
            raise GitHubIdentityError(ERROR_UNAVAILABLE, f"network error for {path}: {exc}") from exc
        if response.status_code != 200:
            self._logger.warning(
                "GitHub identity request not OK",
                extra={"path": path, "status_code": response.status_code},
            )
        return response
