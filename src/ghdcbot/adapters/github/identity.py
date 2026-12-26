from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import httpx

from ghdcbot.adapters.github.app_auth import build_github_httpx_client


@dataclass(frozen=True)
class VerificationMatch:
    found: bool
    location: str | None = None  # e.g. "bio", "gist:<id>", "gist:<id>:<filename>"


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
        """Search for code in GitHub bio or public gists.

        Raises RuntimeError when no match is found and any identity payload was unreadable,
        so callers do not misreport unreadable GitHub responses as a missing code.
        """
        bio, bio_unreadable = self._fetch_bio_with_status(github_user)
        if bio and code in bio:
            return VerificationMatch(found=True, location="bio")

        match, gists_unreadable = self._search_public_gists_with_status(github_user, code)
        if match is not None:
            return match

        if bio_unreadable or gists_unreadable:
            raise RuntimeError(
                "GitHub identity verification data is temporarily unavailable (unreadable payload)."
            )

        return VerificationMatch(found=False, location=None)

    def _safe_json(self, response: httpx.Response, path: str) -> tuple[object, bool]:
        try:
            return response.json(), False
        except (ValueError, TypeError, AttributeError) as exc:
            self._logger.warning(
                "GitHub identity response returned invalid JSON",
                extra={"path": path, "error": str(exc)},
            )
            return None, True

    def _fetch_bio_with_status(self, github_user: str) -> tuple[str | None, bool]:
        path = f"/users/{github_user}"
        response = self._request("GET", path, params={})
        if response is None or response.status_code != 200:
            return None, False
        data, invalid_json = self._safe_json(response, path)
        if invalid_json:
            return None, True
        if not isinstance(data, dict):
            self._logger.warning(
                "GitHub identity bio response returned non-dict payload",
                extra={"path": path, "payload_type": type(data).__name__},
            )
            return None, True
        bio = data.get("bio")
        return (bio if isinstance(bio, str) else None), False

    def _fetch_bio(self, github_user: str) -> str | None:
        bio, _ = self._fetch_bio_with_status(github_user)
        return bio

    def _search_public_gists_with_status(
        self, github_user: str, code: str
    ) -> tuple[VerificationMatch | None, bool]:
        # List public gists for the user.
        path = f"/users/{github_user}/gists"
        response = self._request("GET", path, params={"per_page": 20, "page": 1})
        if response is None or response.status_code != 200:
            return None, False

        gists, invalid_json = self._safe_json(response, path)
        if invalid_json:
            return None, True
        if not isinstance(gists, list):
            self._logger.warning(
                "GitHub identity gists response returned non-list payload",
                extra={"path": path, "payload_type": type(gists).__name__},
            )
            return None, True

        any_unreadable = False
        for gist in gists[:20]:
            if not isinstance(gist, dict):
                self._logger.warning(
                    "GitHub identity gist entry is not a dict",
                    extra={"path": path, "entry_type": type(gist).__name__},
                )
                any_unreadable = True
                continue
            gist_id = gist.get("id")
            if not gist_id:
                continue
            description = gist.get("description") or ""
            if isinstance(description, str) and code in description:
                return VerificationMatch(found=True, location=f"gist:{gist_id}:description"), any_unreadable

            # Fetch gist details to get file raw URLs.
            gist_path = f"/gists/{gist_id}"
            gist_resp = self._request("GET", gist_path, params={})
            if gist_resp is None or gist_resp.status_code != 200:
                continue
            gist_data, detail_invalid_json = self._safe_json(gist_resp, gist_path)
            if detail_invalid_json or not isinstance(gist_data, dict):
                if not detail_invalid_json:
                    self._logger.warning(
                        "GitHub identity gist detail returned non-dict payload",
                        extra={"path": gist_path, "payload_type": type(gist_data).__name__},
                    )
                any_unreadable = True
                continue
            files = gist_data.get("files") or {}
            if not isinstance(files, dict):
                any_unreadable = True
                continue
            for filename, meta in files.items():
                if not isinstance(meta, dict):
                    continue
                raw_url = meta.get("raw_url")
                if not raw_url or not isinstance(raw_url, str):
                    continue
                if self._raw_contains_code(raw_url, code):
                    return VerificationMatch(found=True, location=f"gist:{gist_id}:{filename}"), any_unreadable
        return None, any_unreadable

    def _search_public_gists(self, github_user: str, code: str) -> Iterable[VerificationMatch]:
        match, _ = self._search_public_gists_with_status(github_user, code)
        if match is not None:
            return [match]
        return []

    def _raw_contains_code(self, raw_url: str, code: str) -> bool:
        # Absolute raw gist URLs must not use the authenticated API client.
        try:
            with httpx.Client(timeout=20.0) as raw_client:
                resp = raw_client.get(raw_url, headers={"Accept": "text/plain"})
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub raw fetch failed", extra={"url": raw_url, "error": str(exc)})
            return False
        if resp.status_code != 200:
            return False
        text = resp.text
        # Keep this simple; searching is deterministic.
        return code in text

    def _request(self, method: str, path: str, params: dict | None = None) -> httpx.Response | None:
        try:
            response = self._client.request(method, path, params=params)
        except httpx.HTTPError as exc:
            self._logger.warning("GitHub identity request failed", extra={"path": path, "error": str(exc)})
            return None
        if response.status_code in {401, 403, 404}:
            self._logger.warning(
                "GitHub identity request denied",
                extra={"path": path, "status_code": response.status_code},
            )
            return None
        return response

