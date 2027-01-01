from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client


@dataclass(frozen=True)
class VerificationMatch:
    found: bool
    location: str | None = None  # e.g. "bio", "gist:<id>", "gist:<id>:<filename>"
    error: str | None = None  # e.g. "user-not-found", "rate-limited", "unavailable"


def _is_rate_limited(response: httpx.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    remaining = str(response.headers.get("X-RateLimit-Remaining") or "").strip()
    if remaining == "0":
        return True
    if str(response.headers.get("Retry-After") or "").strip():
        return True
    return "rate limit" in response.text.lower()


def _classify_failure(response: httpx.Response | None, *, allow_not_found: bool = False) -> str:
    if response is None:
        return "unavailable"
    if allow_not_found and response.status_code == 404:
        return "user-not-found"
    if _is_rate_limited(response):
        return "rate-limited"
    return "unavailable"


class GitHubIdentityReader:
    """Read-only helper for Phase-1 identity verification.

    This adapter contains no decision logic; it only fetches public GitHub data
    (profile bio and public gists) and searches for a verification code.
    """

    def __init__(
        self,
        token: str | Callable[[], str],
        api_base: str = "https://api.github.com",
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._logger = logging.getLogger(self.__class__.__name__)
        self._token = token
        self._transport = transport
        if transport is None:
            self._client = build_github_httpx_client(token, api_base=api_base, timeout=20.0)
        else:
            self._client = httpx.Client(
                base_url=api_base,
                headers={"Accept": "application/vnd.github+json"},
                transport=transport,
                timeout=20.0,
            )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def search_verification_code(self, github_user: str, code: str) -> VerificationMatch:
        """Search for code in GitHub bio or public gists."""
        bio, bio_error = self._fetch_bio(github_user)
        if bio_error == "user-not-found":
            return VerificationMatch(found=False, error="user-not-found")
        if bio and code in bio:
            return VerificationMatch(found=True, location="bio")

        gist_match = self._search_public_gists(github_user, code)
        if gist_match.found:
            return gist_match
        if bio_error is not None:
            if bio_error == "rate-limited" or gist_match.error == "rate-limited":
                return VerificationMatch(found=False, error="rate-limited")
            return VerificationMatch(found=False, error=bio_error)
        return gist_match

    def _fetch_bio(self, github_user: str) -> tuple[str | None, str | None]:
        response = self._request("GET", f"/users/{github_user}", params={})
        if response is None or response.status_code != 200:
            return None, _classify_failure(response, allow_not_found=True)
        try:
            data = response.json()
        except ValueError:
            return None, "unavailable"
        if not isinstance(data, dict):
            return None, "unavailable"
        bio = data.get("bio")
        return (bio if isinstance(bio, str) else None), None

    def _search_public_gists(self, github_user: str, code: str) -> VerificationMatch:
        # List public gists for the user.
        response = self._request(
            "GET", f"/users/{github_user}/gists", params={"per_page": 20, "page": 1}
        )
        if response is None or response.status_code != 200:
            return VerificationMatch(found=False, error=_classify_failure(response))

        try:
            gists = response.json()
        except ValueError:
            return VerificationMatch(found=False, error="unavailable")
        if not isinstance(gists, list):
            return VerificationMatch(found=False, error="unavailable")

        lookup_error: str | None = None
        gist_ids: list[str] = []
        for gist in gists[:20]:
            if not isinstance(gist, dict):
                lookup_error = lookup_error or "unavailable"
                continue
            gist_id = gist.get("id")
            if not gist_id:
                lookup_error = lookup_error or "unavailable"
                continue
            description = gist.get("description") or ""
            if isinstance(description, str) and code in description:
                return VerificationMatch(found=True, location=f"gist:{gist_id}:description")
            gist_ids.append(str(gist_id))

        for gist_id in gist_ids:
            # Fetch gist details to get file raw URLs.
            gist_resp = self._request("GET", f"/gists/{gist_id}", params={})
            if gist_resp is None or gist_resp.status_code != 200:
                if gist_resp is not None and gist_resp.status_code == 404:
                    continue
                err = _classify_failure(gist_resp)
                lookup_error = "rate-limited" if err == "rate-limited" else (lookup_error or err)
                continue
            try:
                gist_data = gist_resp.json()
            except ValueError:
                lookup_error = lookup_error or "unavailable"
                continue
            if not isinstance(gist_data, dict):
                lookup_error = lookup_error or "unavailable"
                continue
            files = gist_data.get("files")
            if not isinstance(files, dict):
                lookup_error = lookup_error or "unavailable"
                continue
            for filename, meta in files.items():
                if not isinstance(meta, dict):
                    lookup_error = lookup_error or "unavailable"
                    continue
                raw_url = meta.get("raw_url")
                if not raw_url or not isinstance(raw_url, str):
                    lookup_error = lookup_error or "unavailable"
                    continue
                matched, raw_err = self._raw_contains_code(raw_url, code)
                if matched:
                    return VerificationMatch(found=True, location=f"gist:{gist_id}:{filename}")
                if raw_err is not None:
                    lookup_error = (
                        "rate-limited" if raw_err == "rate-limited" else (lookup_error or raw_err)
                    )
        return VerificationMatch(found=False, location=None, error=lookup_error)

    def _raw_contains_code(self, raw_url: str, code: str) -> tuple[bool, str | None]:
        # Absolute raw gist URLs must not use the authenticated API client.
        try:
            with httpx.Client(timeout=20.0, transport=self._transport) as raw_client:
                resp = raw_client.get(raw_url, headers={"Accept": "text/plain"})
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub raw fetch failed", extra={"url": raw_url, "error": str(exc)}
            )
            return False, "unavailable"
        if resp.status_code == 200:
            return code in resp.text, None
        if resp.status_code == 404:
            return False, None
        return False, _classify_failure(resp)

    def _request(self, method: str, path: str, params: dict | None = None) -> httpx.Response | None:
        try:
            response = self._client.request(method, path, params=params)
        except httpx.HTTPError as exc:
            self._logger.warning(
                "GitHub identity request failed", extra={"path": path, "error": str(exc)}
            )
            return None
        if response.status_code != 200:
            self._logger.warning(
                "GitHub identity request returned error status",
                extra={"path": path, "status_code": response.status_code},
            )
        return response

