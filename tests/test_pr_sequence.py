"""Phase 1 unit tests for pure /pr-sequence logic."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from ghdcbot.engine.pr_sequence import (
    PRSequenceInput,
    classify_pr_readiness,
    compute_effective_ci_status,
    parse_pr_dependencies,
    plan_pr_sequence,
)


def _pr(
    number: int,
    *,
    title: str | None = None,
    created_at: datetime | None = None,
    draft: bool = False,
    base_ref: str = "develop",
    default_branch: str = "develop",
    behind_base: bool = False,
    mergeable: bool | None = True,
    mergeable_state: str | None = "clean",
    check_runs: tuple[dict, ...] = ({"status": "completed", "conclusion": "success"},),
    commit_status_state: str | None = None,
    commit_status_total_count: int | None = None,
    ci_incomplete: bool = False,
    reviews: tuple[dict, ...] = ({"user": {"login": "alice"}, "state": "APPROVED"},),
    reviews_incomplete: bool = False,
    changed_files: frozenset[str] = frozenset({"a.py"}),
    files_truncated: bool = False,
    body: str | None = None,
) -> PRSequenceInput:
    return PRSequenceInput(
        number=number,
        title=title or f"PR #{number}",
        html_url=f"https://github.com/org/repo/pull/{number}",
        author="dev",
        created_at=created_at or datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        draft=draft,
        base_ref=base_ref,
        default_branch=default_branch,
        behind_base=behind_base,
        mergeable=mergeable,
        mergeable_state=mergeable_state,
        check_runs=check_runs,
        commit_status_state=commit_status_state,
        commit_status_total_count=commit_status_total_count,
        ci_incomplete=ci_incomplete,
        reviews=reviews,
        reviews_incomplete=reviews_incomplete,
        changed_files=changed_files,
        files_truncated=files_truncated,
        body=body,
    )


def test_parse_pr_dependencies_variants() -> None:
    body = "Depends on #12\nAlso blocked by #34 and depends on #12 and #999 (self)."
    assert parse_pr_dependencies(body, self_number=999) == (12, 34)
    assert parse_pr_dependencies("Depends on #50", self_number=50) == ()
    assert parse_pr_dependencies(None) == ()


def test_not_ready_reasons() -> None:
    assert classify_pr_readiness(_pr(1, draft=True)) == "Draft PR"
    assert classify_pr_readiness(_pr(2, mergeable=False)) == "Merge conflict"
    assert classify_pr_readiness(_pr(3, mergeable_state="dirty")) == "Merge conflict"
    assert classify_pr_readiness(_pr(4, mergeable=None)) == "Mergeability pending"
    assert classify_pr_readiness(_pr(5, reviews=())) == "Needs review"
    assert (
        classify_pr_readiness(
            _pr(6, base_ref="feature/x", default_branch="develop")
        )
        == "Targets feature/x instead of develop"
    )


def test_approval_then_changes_requested_is_not_ready() -> None:
    reviews = (
        {"user": {"login": "alice"}, "state": "APPROVED"},
        {"user": {"login": "alice"}, "state": "CHANGES_REQUESTED"},
    )
    assert classify_pr_readiness(_pr(10, reviews=reviews)) == "Changes requested"


def test_changes_requested_then_approved_is_ready() -> None:
    reviews = (
        {"user": {"login": "alice"}, "state": "CHANGES_REQUESTED"},
        {"user": {"login": "alice"}, "state": "APPROVED"},
    )
    assert classify_pr_readiness(_pr(11, reviews=reviews)) is None


@pytest.mark.parametrize(
    ("conclusion", "expected_status", "expected_blocker"),
    [
        ("failure", "failing", "CI checks failing"),
        ("timed_out", "failing", "CI checks failing"),
        ("cancelled", "failing", "CI checks failing"),
        ("action_required", "failing", "CI checks failing"),
        ("startup_failure", "failing", "CI checks failing"),
        ("success", "passing", None),
        ("neutral", "unknown", "Needs checking"),
    ],
)
def test_every_ci_check_run_state(conclusion: str, expected_status: str, expected_blocker: str | None) -> None:
    runs = ({"status": "completed", "conclusion": conclusion},)
    assert compute_effective_ci_status(runs) == expected_status
    assert classify_pr_readiness(_pr(20, check_runs=runs)) == expected_blocker


def test_pending_and_unknown_ci_states() -> None:
    pending = ({"status": "in_progress", "conclusion": None},)
    assert compute_effective_ci_status(pending) == "pending"
    assert classify_pr_readiness(_pr(21, check_runs=pending)) == "CI checks pending"

    assert compute_effective_ci_status(()) == "unknown"
    assert classify_pr_readiness(_pr(22, check_runs=())) == "Needs checking"


def test_commit_status_overrides_passing_or_unknown_check_runs() -> None:
    passing_runs = ({"status": "completed", "conclusion": "success"},)
    assert compute_effective_ci_status(passing_runs, "failure") == "failing"
    assert classify_pr_readiness(_pr(23, check_runs=passing_runs, commit_status_state="failure")) == "CI checks failing"
    assert compute_effective_ci_status((), "success") == "passing"
    assert classify_pr_readiness(_pr(24, check_runs=(), commit_status_state="success")) is None


def test_dependency_chain_ordering_and_merged_dependency() -> None:
    base = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    pr1 = _pr(1, created_at=base + timedelta(hours=2), body="Depends on #99")
    pr2 = _pr(2, created_at=base, body="Depends on #1")
    result = plan_pr_sequence([pr2, pr1], dependency_states={99: "merged"})
    assert [item.pr.number for item in result.ready] == [1, 2]
    assert result.not_ready == ()


def test_closed_unmerged_or_unknown_dependency_blocks() -> None:
    pr1 = _pr(1, body="Depends on #50")
    pr2 = _pr(2, body="Depends on #51")
    pr3 = _pr(3, body="Depends on #2")
    result = plan_pr_sequence(
        [pr1, pr2, pr3],
        dependency_states={50: "closed_unmerged", 51: "unknown"},
    )
    assert result.ready == ()
    reasons = {item.pr.number: item.reason for item in result.not_ready}
    assert reasons[1] == "Blocked by #50 (closed without merging)"
    assert reasons[2] == "Blocked by #51 (status unknown)"
    assert reasons[3] == "Blocked by #2"


def test_cycle_does_not_crash_and_moves_prs_to_not_ready() -> None:
    pr1 = _pr(1, body="Depends on #2")
    pr2 = _pr(2, body="Depends on #1")
    pr3 = _pr(3)
    result = plan_pr_sequence([pr1, pr2, pr3])
    assert [item.pr.number for item in result.ready] == [3]
    assert {item.pr.number: item.reason for item in result.not_ready} == {
        1: "Circular dependency",
        2: "Circular dependency",
    }


def test_ties_shared_files_behind_default_branch_and_partial_flags() -> None:
    base = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    two_approvals = (
        {"user": {"login": "a"}, "state": "APPROVED"},
        {"user": {"login": "b"}, "state": "APPROVED"},
    )
    pr10 = _pr(10, reviews=two_approvals, changed_files=frozenset({"x.py", "y.py"}), created_at=base + timedelta(hours=3))
    pr11 = _pr(11, changed_files=frozenset({"x.py"}), created_at=base + timedelta(hours=2), behind_base=True, default_branch="trunk", base_ref="trunk")
    pr12 = _pr(12, changed_files=frozenset({"z.py"}), created_at=base, files_truncated=True)

    result = plan_pr_sequence([pr10, pr11, pr12], prs_truncated=True)
    # pr10 has 2 approvals -> first; pr12 and pr11 have 1 approval & 1 file -> pr12 older than pr11
    assert [item.pr.number for item in result.ready] == [10, 12, 11]
    assert result.prs_truncated is True
    assert result.files_truncated is True
    assert 11 in result.ready[0].shared_with
    assert "Behind trunk (update branch first)" in result.ready[2].reasons
    assert "100+ files (partial)" in result.ready[1].reasons


# ---------------------------------------------------------------------------
# Phase 2 tests: Read-only GitHub methods, pagination, errors, caps
# ---------------------------------------------------------------------------


def test_commit_status_zero_total_count_pending_ignored_and_precedence() -> None:
    # total_count=0 + pending is ignored when check_runs are passing
    passing = ({"status": "completed", "conclusion": "success"},)
    assert compute_effective_ci_status(passing, "pending", 0) == "passing"
    # total_count=0 + pending with no check runs -> unknown ("Needs checking")
    assert compute_effective_ci_status((), "pending", 0) == "unknown"
    # Passing commit status never overrides failing or pending check run
    failing = ({"status": "completed", "conclusion": "failure"},)
    pending = ({"status": "in_progress", "conclusion": None},)
    assert compute_effective_ci_status(failing, "success", 1) == "failing"
    assert compute_effective_ci_status(pending, "success", 1) == "pending"


def test_incomplete_reviews_or_ci_marks_needs_checking() -> None:
    assert classify_pr_readiness(_pr(30, reviews_incomplete=True)) == "Needs checking"
    assert classify_pr_readiness(_pr(31, ci_incomplete=True)) == "Needs checking"


def _make_rest_adapter_with_fake_client(handler):
    import httpx
    from ghdcbot.adapters.github.rest import GitHubRestAdapter

    adapter = object.__new__(GitHubRestAdapter)
    adapter._org = "test-org"
    adapter._logger = __import__("logging").getLogger("test")
    adapter._sync_request_count = 0
    adapter._command_deadline_monotonic = None
    adapter._client = httpx.Client(
        base_url="https://api.github.com",
        transport=httpx.MockTransport(handler),
    )
    return adapter


def test_rest_strict_methods_pagination_and_truncation() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        page = request.url.params.get("page", "1")
        if path == "/repos/test-org/repo/pulls":
            prs = [{"number": i, "title": f"PR {i}", "html_url": f"https://github.com/test-org/repo/pull/{i}"} for i in range(1, 27)]
            return httpx.Response(200, json=prs)
        if path == "/repos/test-org/repo/pulls/1/reviews":
            if page == "1":
                return httpx.Response(
                    200,
                    json=[{"user": {"login": f"u{i}"}, "state": "COMMENTED"} for i in range(100)],
                    headers={"Link": '<https://api.github.com/repos/test-org/repo/pulls/1/reviews?page=2>; rel="next"'},
                )
            return httpx.Response(200, json=[{"user": {"login": "alice"}, "state": "APPROVED"}])
        if path == "/repos/test-org/repo/commits/sha1/check-runs":
            if page == "1":
                return httpx.Response(
                    200,
                    json={"total_count": 101, "check_runs": [{"status": "completed", "conclusion": "success"}] * 100},
                    headers={"Link": '<https://api.github.com/repos/test-org/repo/commits/sha1/check-runs?page=2>; rel="next"'},
                )
            return httpx.Response(
                200,
                json={"total_count": 101, "check_runs": [{"status": "completed", "conclusion": "success"}]},
            )
        if path == "/repos/test-org/repo/commits/sha1/status":
            if page == "1":
                return httpx.Response(
                    200,
                    json={"state": "success", "total_count": 101, "statuses": [{"context": "c"}] * 100},
                    headers={"Link": '<https://api.github.com/repos/test-org/repo/commits/sha1/status?page=2>; rel="next"'},
                )
            return httpx.Response(
                200,
                json={"state": "success", "total_count": 101, "statuses": [{"context": "c2"}]},
            )
        if path == "/repos/test-org/repo/pulls/1/files":
            return httpx.Response(
                200,
                json=[{"filename": f"f{i}.py"} for i in range(100)],
                headers={"Link": '<https://api.github.com/repos/test-org/repo/pulls/1/files?page=2>; rel="next"'},
            )
        return httpx.Response(404)

    adapter = _make_rest_adapter_with_fake_client(handler)
    prs, prs_trunc = adapter.list_repo_open_pull_requests("test-org", "repo", limit=25)
    assert len(prs) == 25
    assert prs_trunc is True

    reviews, rev_inc = adapter.get_pull_request_reviews_paginated("test-org", "repo", 1)
    assert len(reviews) == 101
    assert rev_inc is False

    runs, cr_inc = adapter.get_pull_request_check_runs_paginated("test-org", "repo", "sha1")
    assert len(runs) == 101
    assert cr_inc is False

    st_state, st_total, st_inc = adapter.get_commit_status_paginated("test-org", "repo", "sha1")
    assert st_state == "success"
    assert st_total == 101
    assert st_inc is False

    files, files_trunc = adapter.get_pull_request_files("test-org", "repo", 1, limit=100)
    assert len(files) == 100
    assert files_trunc is True


def test_rest_strict_marks_incomplete_when_max_pages_exceeded() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=[{"user": {"login": "u"}, "state": "APPROVED"}],
            headers={"Link": '<https://api.github.com/next>; rel="next"'},
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    _, incomplete = adapter.get_pull_request_reviews_paginated("test-org", "repo", 1, max_pages=2)
    assert incomplete is True


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_rest_strict_raises_on_401_403_404(status_code: int) -> None:
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    adapter = _make_rest_adapter_with_fake_client(lambda req: httpx.Response(status_code, json={"message": "err"}))
    with pytest.raises(GitHubReadError) as exc_info:
        adapter.get_repository_info("test-org", "repo")
    assert exc_info.value.status_code == status_code


def test_rest_strict_raises_on_timeout_and_rate_limit_without_sleeping(monkeypatch) -> None:
    import time
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    sleep_calls: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleep_calls.append(s))

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    adapter_to = _make_rest_adapter_with_fake_client(timeout_handler)
    with pytest.raises(GitHubReadError):
        adapter_to.get_repository_info("test-org", "repo")

    def rl_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={"message": "rate limit"},
            headers={"Retry-After": "120", "X-RateLimit-Remaining": "0"},
        )

    adapter_rl = _make_rest_adapter_with_fake_client(rl_handler)
    sleep_calls.clear()
    with pytest.raises(GitHubReadError) as exc_info:
        adapter_rl.get_rate_limit_info()
    assert exc_info.value.rate_limited is True
    assert sleep_calls == []


def test_fetch_repo_inputs_only_check_runs_vs_only_commit_statuses_and_dep_cap() -> None:
    from ghdcbot.engine.pr_sequence import fetch_repo_pr_sequence_inputs

    class FakeAdapter:
        def __init__(self, *, mode: str):
            self.mode = mode
            self.fetched_ext_deps: list[int] = []

        def get_repository_info(self, owner, repo):
            return {"default_branch": "develop"}

        def list_repo_open_pull_requests(self, owner, repo, *, limit=25):
            if self.mode == "dep_cap":
                deps_text = " ".join(f"Depends on #{100 + i}" for i in range(1, 23))
                return ([{"number": 1, "title": "PR1", "html_url": "u1"}], False)
            return ([{"number": 1, "title": "PR1", "html_url": "u1"}], False)

        def get_pull_request_strict(self, owner, repo, pr_number):
            if pr_number >= 100:
                self.fetched_ext_deps.append(pr_number)
                return {"number": pr_number, "state": "closed", "merged_at": "2026-12-01T00:00:00Z", "base": {"ref": "develop"}}
            body = " ".join(f"Depends on #{100 + i}" for i in range(1, 23)) if self.mode == "dep_cap" else None
            return {
                "number": pr_number,
                "title": f"PR {pr_number}",
                "html_url": f"https://github.com/{owner}/{repo}/pull/{pr_number}",
                "user": {"login": "dev"},
                "created_at": "2026-12-01T12:00:00Z",
                "draft": False,
                "base": {"ref": "develop"},
                "head": {"sha": "abc"},
                "mergeable": None if self.mode == "mergeable_none" else True,
                "mergeable_state": "clean",
                "body": body,
            }

        def get_pull_request_reviews_paginated(self, owner, repo, pr_number):
            return ([{"user": {"login": "alice"}, "state": "APPROVED"}], False)

        def get_pull_request_check_runs_paginated(self, owner, repo, head_sha):
            if self.mode == "only_statuses":
                return ([], False)
            return ([{"status": "completed", "conclusion": "success"}], False)

        def get_commit_status_paginated(self, owner, repo, head_sha):
            if self.mode == "only_check_runs":
                return ("pending", 0, False)
            if self.mode == "only_statuses":
                return ("failure", 1, False)
            return ("success", 1, False)

        def get_pull_request_files(self, owner, repo, pr_number, *, limit=100):
            return (["a.py"], False)

        def compare_commits(self, owner, repo, base, head):
            return {"behind_by": 0}

    # 1. Repo with only check runs (commit status pending + total_count=0 ignored)
    inputs, deps, _, branch = fetch_repo_pr_sequence_inputs(FakeAdapter(mode="only_check_runs"), "org", "repo")
    assert branch == "develop"
    assert plan_pr_sequence(inputs, dependency_states=deps).ready[0].pr.number == 1

    # 2. Repo with only commit statuses (failing status blocks PR)
    inputs2, deps2, _, _ = fetch_repo_pr_sequence_inputs(FakeAdapter(mode="only_statuses"), "org", "repo")
    res2 = plan_pr_sequence(inputs2, dependency_states=deps2)
    assert res2.ready == ()
    assert res2.not_ready[0].reason == "CI checks failing"

    # 3. mergeable=None -> Mergeability pending
    inputs3, deps3, _, _ = fetch_repo_pr_sequence_inputs(FakeAdapter(mode="mergeable_none"), "org", "repo")
    res3 = plan_pr_sequence(inputs3, dependency_states=deps3)
    assert res3.not_ready[0].reason == "Mergeability pending"

    # 4. External dependency cap at 20 -> remaining 2 deps are unknown and block PR #1
    cap_adapter = FakeAdapter(mode="dep_cap")
    inputs4, deps4, _, _ = fetch_repo_pr_sequence_inputs(cap_adapter, "org", "repo")
    assert len(cap_adapter.fetched_ext_deps) == 20
    assert all(deps4[d] == "merged" for d in range(101, 121))
    assert deps4[121] == "unknown"
    assert deps4[122] == "unknown"
    res4 = plan_pr_sequence(inputs4, dependency_states=deps4)
    assert res4.ready == ()
    assert "status unknown" in res4.not_ready[0].reason


# ---------------------------------------------------------------------------
# Phase 3 tests: Cache, SHA invalidation, quota guard, in-flight & global cap
# ---------------------------------------------------------------------------


class _FakePhase3Adapter:
    def __init__(
        self,
        *,
        head_sha: str = "sha1",
        remaining_quota: int = 1000,
        open_pr_count: int = 2,
        fail_on_fetch: bool = False,
        incomplete_ci: bool = False,
        delay_seconds: float = 0.0,
    ) -> None:
        import threading

        self.head_sha = head_sha
        self.remaining_quota = remaining_quota
        self.open_pr_count = open_pr_count
        self.fail_on_fetch = fail_on_fetch
        self.incomplete_ci = incomplete_ci
        self.delay_seconds = delay_seconds

        self._lock = threading.Lock()
        self.active_requests = 0
        self.max_active_requests = 0
        self.list_open_calls = 0

    def _track_enter(self) -> None:
        import time

        with self._lock:
            self.active_requests += 1
            if self.active_requests > self.max_active_requests:
                self.max_active_requests = self.active_requests
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)

    def _track_exit(self) -> None:
        with self._lock:
            self.active_requests -= 1

    def get_repository_info(self, owner, repo):
        self._track_enter()
        try:
            return {"default_branch": "main"}
        finally:
            self._track_exit()

    def get_branch_head_sha(self, owner, repo, branch):
        self._track_enter()
        try:
            return self.head_sha
        finally:
            self._track_exit()

    def get_rate_limit_info(self):
        self._track_enter()
        try:
            return {"remaining": self.remaining_quota, "limit": 5000, "reset": 9999999999}
        finally:
            self._track_exit()

    def list_repo_open_pull_requests(self, owner, repo, *, limit=25):
        from ghdcbot.adapters.github.rest import GitHubReadError

        self._track_enter()
        try:
            with self._lock:
                self.list_open_calls += 1
            if self.fail_on_fetch:
                raise GitHubReadError("boom", status_code=503)
            prs = [
                {"number": i, "title": f"PR {i}", "html_url": f"https://github.com/{owner}/{repo}/pull/{i}"}
                for i in range(1, self.open_pr_count + 1)
            ]
            return prs, False
        finally:
            self._track_exit()

    def get_pull_request_strict(self, owner, repo, pr_number):
        self._track_enter()
        try:
            return {
                "number": pr_number,
                "title": f"PR {pr_number}",
                "html_url": f"https://github.com/{owner}/{repo}/pull/{pr_number}",
                "user": {"login": "dev"},
                "created_at": "2026-12-01T12:00:00Z",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": f"prsha{pr_number}"},
                "mergeable": True,
                "mergeable_state": "clean",
                "body": None,
            }
        finally:
            self._track_exit()

    def get_pull_request_reviews_paginated(self, owner, repo, pr_number):
        self._track_enter()
        try:
            return ([{"user": {"login": "alice"}, "state": "APPROVED"}], False)
        finally:
            self._track_exit()

    def get_pull_request_check_runs_paginated(self, owner, repo, head_sha):
        self._track_enter()
        try:
            return ([{"status": "completed", "conclusion": "success"}], self.incomplete_ci)
        finally:
            self._track_exit()

    def get_commit_status_paginated(self, owner, repo, head_sha):
        self._track_enter()
        try:
            return ("success", 1, False)
        finally:
            self._track_exit()

    def get_pull_request_files(self, owner, repo, pr_number, *, limit=100):
        self._track_enter()
        try:
            return ([f"file_{pr_number}.py"], False)
        finally:
            self._track_exit()

    def compare_commits(self, owner, repo, base, head):
        self._track_enter()
        try:
            return {"behind_by": 0}
        finally:
            self._track_exit()


def test_cache_expiry_and_sha_change_with_fake_clock() -> None:
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    now_mono = [100.0]
    now_utc = [datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)]
    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: now_mono[0])
    service = PRSequenceService(cache=cache, utc_clock=lambda: now_utc[0])
    adapter = _FakePhase3Adapter(head_sha="sha1")

    r1 = service.get_sequence(adapter, "org", "repo")
    assert r1.cached is False
    assert adapter.list_open_calls == 1

    # Within 60s & same SHA -> cache hit
    now_mono[0] = 130.0
    r2 = service.get_sequence(adapter, "org", "repo")
    assert r2.cached is True
    assert r2.stale is False
    assert adapter.list_open_calls == 1

    # Expired at 60s -> re-fetch
    now_mono[0] = 160.0
    r3 = service.get_sequence(adapter, "org", "repo")
    assert r3.cached is False
    assert adapter.list_open_calls == 2

    # Default branch SHA changed within TTL -> re-fetch
    now_mono[0] = 170.0
    adapter.head_sha = "sha2"
    r4 = service.get_sequence(adapter, "org", "repo")
    assert r4.cached is False
    assert adapter.list_open_calls == 3


def test_quota_guard_stale_fallback_and_try_again_later() -> None:
    from ghdcbot.engine.pr_sequence import (
        PRSequenceCache,
        PRSequenceQuotaError,
        PRSequenceService,
    )

    now_mono = [100.0]
    checked_time = datetime(2026, 12, 27, 12, 0, 0, tzinfo=UTC)
    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: now_mono[0])
    service = PRSequenceService(cache=cache, utc_clock=lambda: checked_time)
    adapter = _FakePhase3Adapter(head_sha="sha1", remaining_quota=1000, open_pr_count=2)

    r1 = service.get_sequence(adapter, "org", "repo")
    assert r1.checked_at == checked_time

    # Expire TTL, drop quota below (6*2 + 20 + 200 = 232) -> same SHA returns stale with check time
    now_mono[0] = 200.0
    adapter.remaining_quota = 231
    stale_res = service.get_sequence(adapter, "org", "repo")
    assert stale_res.cached is True
    assert stale_res.stale is True
    assert stale_res.checked_at == checked_time

    # SHA changed while quota is low -> must say try again later (never serve wrong-SHA cache)
    adapter.head_sha = "sha2"
    with pytest.raises(PRSequenceQuotaError, match="try again later"):
        service.get_sequence(adapter, "org", "repo")


def test_incomplete_result_is_never_cached() -> None:
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: 100.0)
    service = PRSequenceService(cache=cache)
    adapter = _FakePhase3Adapter(incomplete_ci=True)

    r1 = service.get_sequence(adapter, "org", "repo")
    assert r1.incomplete is True
    assert r1.not_ready[0].reason == "Needs checking"

    # Second call must re-fetch because incomplete result was not cached
    r2 = service.get_sequence(adapter, "org", "repo")
    assert r2.cached is False
    assert adapter.list_open_calls == 2


def test_simultaneous_requests_share_fetch_and_retry_after_failure() -> None:
    from concurrent.futures import ThreadPoolExecutor
    from ghdcbot.adapters.github.rest import GitHubReadError
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    service = PRSequenceService(cache=PRSequenceCache(monotonic_clock=lambda: 100.0))

    # 1. Shared failure wakes all waiting callers with GitHubReadError, then next call retries
    failing_adapter = _FakePhase3Adapter(fail_on_fetch=True, delay_seconds=0.05)
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(service.get_sequence, failing_adapter, "org", "repo") for _ in range(4)]
        for fut in futs:
            with pytest.raises(GitHubReadError):
                fut.result()
    assert failing_adapter.list_open_calls == 1

    # Retry succeeds now
    failing_adapter.fail_on_fetch = False
    ok_res = service.get_sequence(failing_adapter, "org", "repo")
    assert len(ok_res.ready) == 2
    assert failing_adapter.list_open_calls == 2


def test_two_repos_at_once_respect_global_5_request_cap() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    shared_sem = threading.Semaphore(5)
    service = PRSequenceService(
        cache=PRSequenceCache(monotonic_clock=lambda: 100.0),
        request_semaphore=shared_sem,
    )
    adapter = _FakePhase3Adapter(open_pr_count=6, delay_seconds=0.02)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_a = pool.submit(service.get_sequence, adapter, "org", "repo-a")
        f_b = pool.submit(service.get_sequence, adapter, "org", "repo-b")
        res_a = f_a.result()
        res_b = f_b.result()

    assert len(res_a.ready) == 6
    assert len(res_b.ready) == 6
    assert adapter.max_active_requests <= 5


# ---------------------------------------------------------------------------
# Phase 4 tests: Config flag, formatter, bot command, permissions, audit
# ---------------------------------------------------------------------------


def test_discord_config_enable_pr_sequence_off_by_default() -> None:
    from ghdcbot.config.models import DiscordConfig

    cfg = DiscordConfig(guild_id="123", token="tok")
    assert cfg.enable_pr_sequence is False


def test_build_pr_sequence_embed_empty_none_ready_notices_and_limits() -> None:
    from ghdcbot.engine.pr_sequence import PRSequenceResult, build_pr_sequence_embed

    checked = datetime(2026, 12, 27, 13, 0, tzinfo=UTC)

    # 1. No open PRs
    empty_res = PRSequenceResult(ready=(), not_ready=(), checked_at=checked, default_branch="main")
    emb_empty = build_pr_sequence_embed(empty_res, org="AOSSIE-Org", repo="Gitcord")
    empty_fields = {f["name"]: f["value"] for f in emb_empty["fields"]}
    assert "No open pull requests found." in empty_fields["📋 Open Pull Requests"]
    assert empty_fields["Target Branch"] == "`main`"
    assert empty_fields["Checked At"] == "2026-12-27 13:00 UTC"
    assert "Checked:" not in emb_empty["description"]
    assert "Suggestion only" in emb_empty["description"]

    # 2. None ready + all notice flags
    nr_res = plan_pr_sequence([_pr(1, draft=True)])
    nr_res = PRSequenceResult(
        ready=nr_res.ready,
        not_ready=nr_res.not_ready,
        prs_truncated=True,
        files_truncated=True,
        incomplete=True,
        stale=True,
        cached=True,
        checked_at=checked,
        default_branch="main",
    )
    emb_nr = build_pr_sequence_embed(nr_res, org="AOSSIE-Org", repo="Gitcord")
    nr_fields = {f["name"]: f["value"] for f in emb_nr["fields"]}
    assert "✅ Suggested order (0)" in nr_fields
    assert "⏸️ Not ready (1)" in nr_fields
    assert "Older cached result" in emb_nr["description"]
    assert "capped at 25 open PRs" in emb_nr["description"]
    assert "capped at 100 files per PR" in emb_nr["description"]
    assert "Incomplete" in emb_nr["description"]

    # 3. Long list stays within Discord embed limits and states omitted count
    many_prs = [
        _pr(i, title=f"Very long pull request title number {i} " + ("x" * 70))
        for i in range(1, 26)
    ]
    long_res = plan_pr_sequence(many_prs)
    emb_long = build_pr_sequence_embed(long_res, org="AOSSIE-Org", repo="Gitcord")
    total_chars = (
        len(emb_long["title"])
        + len(emb_long["description"])
        + len(emb_long["footer"]["text"])
        + sum(len(f["name"]) + len(f["value"]) for f in emb_long["fields"])
    )
    assert total_chars <= 5800
    assert all(len(f["value"]) <= 1024 for f in emb_long["fields"])
    long_fields = {f["name"]: f["value"] for f in emb_long["fields"]}
    assert "more PR(s) omitted" in long_fields[f"✅ Suggested order ({len(long_res.ready)})"]
    assert "omitted" in emb_long["footer"]["text"]


def _setup_pr_sequence_cmd(
    tmp_path,
    *,
    enable_pr_sequence: bool = True,
    fake_gh=None,
    storage_override=None,
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch
    from ghdcbot.adapters.storage.sqlite import SqliteStorage
    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        AssignmentConfig,
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        PermissionConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    storage = storage_override or SqliteStorage(str(tmp_path))
    if hasattr(storage, "init_schema"):
        storage.init_schema()

    gh = fake_gh or _FakePhase3Adapter(open_pr_count=2)
    cfg = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            data_dir=str(tmp_path),
            github_adapter="x:y",
            discord_adapter="x:y",
            storage_adapter="x:y",
        ),
        github=GitHubConfig(
            org="testorg",
            token="CANARY_ghp_secret_1234",
            repos=RepoFilterConfig(mode="allow", names=["allowed-repo"]),
            permissions=PermissionConfig(read=True, write=False),
        ),
        discord=DiscordConfig(
            guild_id="999",
            token="CANARY_discord_secret_5678",
            enable_pr_sequence=enable_pr_sequence,
            permissions=PermissionConfig(read=True, write=False),
        ),
        assignments=AssignmentConfig(issue_assignees=["Mentor"]),
    )

    commands: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def event(self, fn):
            return fn

        def run(self, token: str) -> None:
            pass

    class FakeTree:
        def __init__(self, client) -> None:
            pass

        def command(self, **kwargs):
            def decorator(fn):
                commands[kwargs["name"]] = fn
                fn.autocomplete = lambda _param: (lambda ac_fn: ac_fn)
                return fn

            return decorator

        def group(self, **kwargs):
            return self

        def error(self, fn):
            return fn

        def add_command(self, cmd, **kwargs):
            return None

        async def sync(self, **kwargs):
            return []

    def fake_build_adapter(spec: str, **kwargs):
        if "github" in kwargs or "org" in kwargs:
            return gh
        if "data_dir" in kwargs:
            return storage
        return MagicMock()

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.build_adapter", side_effect=fake_build_adapter),
        patch("ghdcbot.bot.discord.Client", FakeClient),
        patch("ghdcbot.bot.app_commands.CommandTree", return_value=FakeTree(None)),
        patch("ghdcbot.bot.register_social_commands"),
        patch("ghdcbot.bot.configure_logging"),
        patch("ghdcbot.bot.resolve_github_token", return_value="CANARY_ghp_secret_1234"),
    ):
        run_bot(str(tmp_path / "config.yaml"))

    return commands["pr-sequence"], gh, storage


def _make_interaction(*, roles: list[str], user_id: int = 42):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    interaction = MagicMock()
    interaction.user = SimpleNamespace(
        id=user_id,
        roles=[SimpleNamespace(id=i + 1, name=r) for i, r in enumerate(roles)],
        guild_permissions=SimpleNamespace(administrator=False),
    )
    interaction.response = MagicMock()
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock()
    return interaction


@pytest.mark.asyncio
async def test_pr_sequence_cmd_blocks_denied_disabled_and_disallowed_without_github_calls(tmp_path) -> None:
    from unittest.mock import MagicMock

    # 1. Permission denied -> 0 GitHub calls
    gh1 = MagicMock()
    cmd1, _, _ = _setup_pr_sequence_cmd(tmp_path / "t1", enable_pr_sequence=True, fake_gh=gh1)
    inter1 = _make_interaction(roles=["Contributor"])
    await cmd1(inter1, repo="allowed-repo")
    assert gh1.method_calls == []
    assert inter1.response.defer.await_count == 0
    assert inter1.response.send_message.await_args.kwargs["ephemeral"] is True

    # 2. Disabled flag -> 0 GitHub calls
    gh2 = MagicMock()
    cmd2, _, _ = _setup_pr_sequence_cmd(tmp_path / "t2", enable_pr_sequence=False, fake_gh=gh2)
    inter2 = _make_interaction(roles=["Mentor"])
    await cmd2(inter2, repo="allowed-repo")
    assert gh2.method_calls == []
    assert inter2.response.defer.await_count == 0
    assert "disabled" in inter2.response.send_message.await_args.args[0]

    # 3. Disallowed repo -> 0 GitHub calls
    gh3 = MagicMock()
    cmd3, _, _ = _setup_pr_sequence_cmd(tmp_path / "t3", enable_pr_sequence=True, fake_gh=gh3)
    inter3 = _make_interaction(roles=["Mentor"])
    await cmd3(inter3, repo="secret-other-repo")
    assert gh3.method_calls == []
    assert inter3.response.defer.await_count == 0
    assert "not allowed" in inter3.response.send_message.await_args.args[0]


@pytest.mark.asyncio
async def test_pr_sequence_cmd_success_cooldown_audit_and_error_sanitization(tmp_path) -> None:
    import discord
    from ghdcbot.adapters.github.rest import GitHubReadError

    # 1. Happy path + failed audit write must not break command
    gh_ok = _FakePhase3Adapter(open_pr_count=2)
    cmd_ok, _, storage = _setup_pr_sequence_cmd(tmp_path / "ok", enable_pr_sequence=True, fake_gh=gh_ok)

    # Verify 30s cooldown is registered on the command
    checks = getattr(cmd_ok, "__discord_app_commands_checks__", [])
    assert checks

    inter_ok = _make_interaction(roles=["Mentor"], user_id=777)
    # Break append_audit_event to confirm command still succeeds
    storage.append_audit_event = lambda _ev: (_ for _ in ()).throw(OSError("disk full"))
    await cmd_ok(inter_ok, repo="allowed-repo")

    inter_ok.response.defer.assert_awaited_once_with(ephemeral=True)
    send_kwargs = inter_ok.followup.send.await_args.kwargs
    assert send_kwargs["ephemeral"] is True
    am = send_kwargs["allowed_mentions"]
    assert am.to_dict() == discord.AllowedMentions.none().to_dict()
    assert "PR Merge Sequence — allowed-repo" in send_kwargs["embed"].title

    # 2. Normal audit write succeeds
    cmd_audit, _, storage_audit = _setup_pr_sequence_cmd(tmp_path / "audit", enable_pr_sequence=True, fake_gh=_FakePhase3Adapter(open_pr_count=1))
    inter_audit = _make_interaction(roles=["Mentor"], user_id=888)
    await cmd_audit(inter_audit, repo="allowed-repo")
    events = storage_audit.list_audit_events()
    assert any(e.get("event_type") == "pr_sequence_viewed" and e.get("actor_id") == "888" for e in events)

    # 3. GitHub error & low quota produce short private messages without leaking tokens or tracebacks
    class _SecretLeakingAdapter(_FakePhase3Adapter):
        def list_repo_open_pull_requests(self, owner, repo, *, limit=25):
            raise GitHubReadError("RAW_ERROR CANARY_ghp_secret_1234", status_code=403)

    cmd_err, _, _ = _setup_pr_sequence_cmd(tmp_path / "err", enable_pr_sequence=True, fake_gh=_SecretLeakingAdapter())
    inter_err = _make_interaction(roles=["Mentor"])
    await cmd_err(inter_err, repo="allowed-repo")
    err_msg = inter_err.followup.send.await_args.args[0]
    assert inter_err.followup.send.await_args.kwargs["ephemeral"] is True
    assert "CANARY" not in err_msg
    assert "Traceback" not in err_msg
    assert "RAW_ERROR" not in err_msg

    cmd_quota, _, _ = _setup_pr_sequence_cmd(
        tmp_path / "quota",
        enable_pr_sequence=True,
        fake_gh=_FakePhase3Adapter(remaining_quota=50, open_pr_count=2),
    )
    inter_quota = _make_interaction(roles=["Mentor"])
    await cmd_quota(inter_quota, repo="allowed-repo")
    q_msg = inter_quota.followup.send.await_args.args[0]
    assert "quota" in q_msg.lower()
    assert "try again later" in q_msg.lower()


# ---------------------------------------------------------------------------
# CodeRabbit review regression tests
# ---------------------------------------------------------------------------


def test_parse_pr_dependencies_ignores_oversized_digit_sequences() -> None:
    huge = "Depends on #" + ("9" * 5000) + " and depends on #42"
    assert parse_pr_dependencies(huge) == (42,)


def test_stale_check_run_with_success_returns_unknown_needs_checking() -> None:
    runs = (
        {"status": "completed", "conclusion": "success"},
        {"status": "completed", "conclusion": "stale"},
    )
    assert compute_effective_ci_status(runs) == "unknown"
    assert classify_pr_readiness(_pr(50, check_runs=runs)) == "Needs checking"
    assert compute_effective_ci_status(({"status": "completed", "conclusion": "stale"},), "success", 1) == "unknown"


def test_rest_percent_encodes_branch_names_with_hash() -> None:
    import httpx

    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.raw_path.decode("ascii"))
        if "git/ref/heads/" in request.url.path:
            return httpx.Response(200, json={"object": {"sha": "abc123"}})
        return httpx.Response(200, json={"behind_by": 1})

    adapter = _make_rest_adapter_with_fake_client(handler)
    sha = adapter.get_branch_head_sha("test-org", "repo", "release#1")
    cmp_data = adapter.compare_commits("test-org", "repo", "release#1", "head#2")
    assert sha == "abc123"
    assert cmp_data["behind_by"] == 1
    assert "/repos/test-org/repo/git/ref/heads/release%231" in seen_paths
    assert "/repos/test-org/repo/compare/release%231...head%232" in seen_paths


def test_rest_paginated_enforces_200_call_reserve_per_page() -> None:
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(
            200,
            json=[{"user": {"login": "u"}, "state": "COMMENTED"}] * 100,
            headers={
                "Link": '<https://api.github.com/repos/test-org/repo/pulls/1/reviews?page=2>; rel="next"',
                "X-RateLimit-Remaining": "195",
            },
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    with pytest.raises(GitHubReadError) as exc_info:
        adapter.get_pull_request_reviews_paginated("test-org", "repo", 1, min_remaining_reserve=200)
    assert exc_info.value.rate_limited is True
    assert calls[0] == 1


def test_head_sha_change_mid_fetch_marks_incomplete_and_skips_cache() -> None:
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    class _HeadChangingAdapter(_FakePhase3Adapter):
        def __init__(self) -> None:
            super().__init__(open_pr_count=1)
            self.pr_detail_calls = 0

        def get_pull_request_strict(self, owner, repo, pr_number):
            self.pr_detail_calls += 1
            sha = "sha_old" if self.pr_detail_calls == 1 else "sha_new"
            return {
                "number": pr_number,
                "title": "Race PR",
                "html_url": f"https://github.com/{owner}/{repo}/pull/{pr_number}",
                "user": {"login": "dev"},
                "created_at": "2026-12-01T12:00:00Z",
                "draft": False,
                "base": {"ref": "main"},
                "head": {"sha": sha},
                "mergeable": True,
                "mergeable_state": "clean",
                "body": None,
            }

    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: 100.0)
    service = PRSequenceService(cache=cache)
    adapter = _HeadChangingAdapter()
    res = service.get_sequence(adapter, "org", "repo")
    assert res.incomplete is True
    assert res.ready == ()
    assert res.not_ready[0].reason == "Needs checking"
    assert cache.get_fresh("org", "repo", default_branch_sha="sha1") is None


@pytest.mark.asyncio
async def test_pr_sequence_cmd_rejects_path_traversal_in_deny_mode(tmp_path) -> None:
    from unittest.mock import MagicMock, patch
    from ghdcbot.adapters.storage.sqlite import SqliteStorage
    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import (
        AssignmentConfig,
        BotConfig,
        DiscordConfig,
        GitHubConfig,
        PermissionConfig,
        RepoFilterConfig,
        RuntimeConfig,
    )

    storage = SqliteStorage(str(tmp_path))
    storage.init_schema()
    fake_gh = MagicMock()
    cfg = BotConfig(
        runtime=RuntimeConfig(
            mode="dry-run",
            data_dir=str(tmp_path),
            github_adapter="x:y",
            discord_adapter="x:y",
            storage_adapter="x:y",
        ),
        github=GitHubConfig(
            org="testorg",
            token="CANARY_ghp_1234",
            repos=RepoFilterConfig(mode="deny", names=["secret"]),
            permissions=PermissionConfig(read=True, write=False),
        ),
        discord=DiscordConfig(
            guild_id="999",
            token="CANARY_dc_5678",
            enable_pr_sequence=True,
            permissions=PermissionConfig(read=True, write=False),
        ),
        assignments=AssignmentConfig(issue_assignees=["Mentor"]),
    )
    commands: dict[str, object] = {}

    class FakeClient:
        def __init__(self, *a, **kw): pass
        def event(self, fn): return fn
        def run(self, t): pass

    class FakeTree:
        def __init__(self, c): pass
        def command(self, **kw):
            def dec(fn):
                commands[kw["name"]] = fn
                fn.autocomplete = lambda _p: (lambda ac: ac)
                return fn
            return dec
        def group(self, **kw): return self
        def error(self, fn): return fn
        def add_command(self, cmd, **kw): pass
        async def sync(self, **kw): return []

    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.build_adapter", side_effect=lambda s, **kw: fake_gh if ("github" in kw or "org" in kw) else storage),
        patch("ghdcbot.bot.discord.Client", FakeClient),
        patch("ghdcbot.bot.app_commands.CommandTree", return_value=FakeTree(None)),
        patch("ghdcbot.bot.register_social_commands"),
        patch("ghdcbot.bot.configure_logging"),
        patch("ghdcbot.bot.resolve_github_token", return_value="CANARY_ghp_1234"),
    ):
        run_bot(str(tmp_path / "config.yaml"))

    inter = _make_interaction(roles=["Mentor"])
    await commands["pr-sequence"](inter, repo="public/../secret")
    assert fake_gh.method_calls == []
    assert inter.response.defer.await_count == 0
    assert "not allowed" in inter.response.send_message.await_args.args[0]


def test_rest_paginated_stops_when_remaining_equals_reserve() -> None:
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(
            200,
            json=[{"user": {"login": "u"}, "state": "COMMENTED"}] * 100,
            headers={
                "Link": '<https://api.github.com/repos/test-org/repo/pulls/1/reviews?page=2>; rel="next"',
                "X-RateLimit-Remaining": "200",
            },
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    with pytest.raises(GitHubReadError) as exc_info:
        adapter.get_pull_request_reviews_paginated("test-org", "repo", 1, min_remaining_reserve=200)
    assert exc_info.value.rate_limited is True
    assert calls[0] == 1


def test_service_passes_custom_reserve_to_paginated_reads() -> None:
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    seen_reserves: list[int | None] = []

    class _ReserveCapturingAdapter(_FakePhase3Adapter):
        def get_pull_request_reviews_paginated(self, owner, repo, pr_number, *, min_remaining_reserve=200):
            seen_reserves.append(min_remaining_reserve)
            return super().get_pull_request_reviews_paginated(owner, repo, pr_number)

        def get_pull_request_check_runs_paginated(self, owner, repo, head_sha, *, min_remaining_reserve=200):
            seen_reserves.append(min_remaining_reserve)
            return super().get_pull_request_check_runs_paginated(owner, repo, head_sha)

        def get_commit_status_paginated(self, owner, repo, head_sha, *, min_remaining_reserve=200):
            seen_reserves.append(min_remaining_reserve)
            return super().get_commit_status_paginated(owner, repo, head_sha)

    service = PRSequenceService(
        cache=PRSequenceCache(monotonic_clock=lambda: 100.0),
        rate_limit_reserve=500,
    )
    adapter = _ReserveCapturingAdapter(open_pr_count=1, remaining_quota=1000)
    service.get_sequence(adapter, "org", "repo")
    assert seen_reserves == [500, 500, 500]


def test_rest_reviews_100_items_without_next_link_stops_in_one_request() -> None:
    import httpx

    calls = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        return httpx.Response(
            200,
            json=[{"user": {"login": f"u{i}"}, "state": "APPROVED"} for i in range(100)],
            headers={"X-RateLimit-Remaining": "200"},
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    reviews, incomplete = adapter.get_pull_request_reviews_paginated(
        "test-org", "repo", 1, min_remaining_reserve=200
    )
    assert len(reviews) == 100
    assert incomplete is False
    assert calls[0] == 1


def test_rest_strict_preserves_in_flight_reservations_and_ignores_stale_higher_header() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    both_in_flight = threading.Barrier(3, timeout=2.0)
    release_first = threading.Event()
    release_second = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/seed":
            return httpx.Response(
                200,
                json={"ok": 1},
                headers={"X-RateLimit-Remaining": "202", "X-RateLimit-Reset": "999999"},
            )
        both_in_flight.wait()
        if path == "/r1":
            # Worker 1 returns 201 and finishes FIRST
            assert release_first.wait(timeout=2.0)
            return httpx.Response(
                200,
                json={"ok": 1},
                headers={"X-RateLimit-Remaining": "201", "X-RateLimit-Reset": "999999"},
            )
        # Worker 2 returns stale higher 202 and finishes SECOND
        assert release_second.wait(timeout=2.0)
        return httpx.Response(
            200,
            json={"ok": 2},
            headers={"X-RateLimit-Remaining": "202", "X-RateLimit-Reset": "999999"},
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    adapter._request_strict_json("/seed", min_remaining_reserve=200)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_first = pool.submit(adapter._request_strict_json, "/r1", None, min_remaining_reserve=200)
        f_second = pool.submit(adapter._request_strict_json, "/r2", None, min_remaining_reserve=200)
        # Wait until both workers are confirmed in flight at the same time.
        both_in_flight.wait()
        # With 202 - 2 == 200 <= 200, a 3rd concurrent request must be rejected immediately.
        with pytest.raises(GitHubReadError) as exc_info:
            adapter._request_strict_json("/r3", min_remaining_reserve=200)
        assert exc_info.value.rate_limited is True

        # Release 201 first, verify stored quota is 201, then release stale 202 and verify 201 is kept.
        release_first.set()
        f_first.result()
        assert adapter._strict_last_rate_limit_remaining == 201
        assert adapter._strict_in_flight == 1

        release_second.set()
        f_second.result()

    assert adapter._strict_in_flight == 0
    assert adapter._strict_last_rate_limit_remaining == 201


def test_rest_strict_retains_debit_on_unknown_outcome_and_ignores_older_reset_window() -> None:
    import httpx
    from ghdcbot.adapters.github.rest import GitHubReadError

    step = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        step[0] += 1
        if step[0] == 1:
            return httpx.Response(
                200,
                json={"ok": 1},
                headers={"X-RateLimit-Remaining": "202", "X-RateLimit-Reset": "2000"},
            )
        if step[0] == 2:
            # Older reset window (1000 < 2000) with different remaining must be ignored
            return httpx.Response(
                200,
                json={"ok": 2},
                headers={"X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "1000"},
            )
        raise httpx.ConnectError("lost connection")

    adapter = _make_rest_adapter_with_fake_client(handler)
    adapter._request_strict_json("/s1", min_remaining_reserve=200)
    adapter._request_strict_json("/s2", min_remaining_reserve=200)
    assert adapter._strict_rate_limit_reset_epoch == 2000
    assert adapter._strict_last_rate_limit_remaining == 202

    # Step 3 fails with unknown outcome -> conservative debits reduce 202 -> 201 -> 200 before retry stops at reserve
    with pytest.raises(GitHubReadError):
        adapter._request_strict_json("/s3", min_remaining_reserve=200)
    assert adapter._strict_in_flight == 0
    assert adapter._strict_last_rate_limit_remaining == 200


def test_service_late_rate_limit_triggers_stale_fallback_or_quota_error() -> None:
    from ghdcbot.adapters.github.rest import GitHubReadError
    from ghdcbot.engine.pr_sequence import (
        PRSequenceCache,
        PRSequenceQuotaError,
        PRSequenceService,
    )

    class _LateRateLimitAdapter(_FakePhase3Adapter):
        def __init__(self) -> None:
            super().__init__(head_sha="sha1", remaining_quota=1000, open_pr_count=1)
            self.fail_late = False

        def get_pull_request_reviews_paginated(self, owner, repo, pr_number):
            if self.fail_late:
                raise GitHubReadError("reserve reached mid-pagination", rate_limited=True)
            return super().get_pull_request_reviews_paginated(owner, repo, pr_number)

    now_mono = [100.0]
    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: now_mono[0])
    service = PRSequenceService(cache=cache)
    adapter = _LateRateLimitAdapter()

    service.get_sequence(adapter, "org", "repo")
    now_mono[0] = 200.0
    adapter.fail_late = True
    stale_res = service.get_sequence(adapter, "org", "repo")
    assert stale_res.cached is True
    assert stale_res.stale is True

    adapter.head_sha = "sha2"
    with pytest.raises(PRSequenceQuotaError, match="try again later"):
        service.get_sequence(adapter, "org", "repo")


def test_pr_sequence_autocomplete_denies_unauthorized_member() -> None:
    """Unauthorized users must get [] from /pr-sequence autocomplete with zero GitHub calls."""
    import asyncio
    from unittest.mock import MagicMock, patch
    import discord
    from ghdcbot.bot import run_bot
    from ghdcbot.config.models import BotConfig, DiscordConfig, GitHubConfig, RuntimeConfig

    cfg = BotConfig(
        runtime=RuntimeConfig(
            data_dir="./data",
            github_adapter="ghdcbot.adapters.github.rest:GitHubRestAdapter",
            discord_adapter="ghdcbot.adapters.discord.api:DiscordApiAdapter",
            storage_adapter="ghdcbot.adapters.storage.sqlite:SqliteStorage",
        ),
        github=GitHubConfig(org="test-org"),
        discord=DiscordConfig(guild_id="123", token="fake", enable_pr_sequence=True),
    )

    captured = []
    orig_tree_init = discord.app_commands.CommandTree.__init__

    def mock_tree_init(tree_self, client):
        captured.append(tree_self)
        orig_tree_init(tree_self, client)

    mock_gh = MagicMock()
    with (
        patch("ghdcbot.bot.load_config", return_value=cfg),
        patch("ghdcbot.bot.resolve_github_token", return_value="fake"),
        patch("ghdcbot.bot.build_adapter", return_value=mock_gh),
        patch("ghdcbot.bot.GitHubIdentityReader"),
        patch("ghdcbot.bot.IdentityLinkService"),
        patch("ghdcbot.bot.SocialProfileService"),
        patch("discord.app_commands.CommandTree.__init__", mock_tree_init),
        patch("discord.Client.run", side_effect=SystemExit(0)),
    ):
        try:
            run_bot("dummy.yaml")
        except SystemExit:
            pass

    tree = captured[0]
    cmd = next(c for c in tree.get_commands(guild=discord.Object(id=123)) if c.name == "pr-sequence")
    ac = cmd._params["repo"].autocomplete

    interaction = MagicMock()
    interaction.user = MagicMock(roles=[], guild_permissions=MagicMock(administrator=False))
    with patch("ghdcbot.bot.get_repo_suggestions") as mock_suggest:
        choices = asyncio.run(ac(interaction, "repo"))
        assert choices == []
        mock_suggest.assert_not_called()


def test_strict_request_checks_reserve_before_retry_attempt() -> None:
    """A retry attempt must be blocked if the prior attempt's response reached the reserve."""
    import httpx
    from unittest.mock import MagicMock
    from ghdcbot.adapters.github.rest import GitHubReadError, GitHubRestAdapter

    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._logger = MagicMock()
    adapter._deadline_local = MagicMock(deadline=None)
    adapter._sync_request_count = 0

    calls = 0

    def fake_request(method, path, **kwargs):
        nonlocal calls
        calls += 1
        return httpx.Response(
            502,
            headers={"X-RateLimit-Remaining": "200", "X-RateLimit-Reset": "999999"},
            request=httpx.Request(method, f"https://api.github.com{path}"),
        )

    adapter._client = MagicMock(request=fake_request)
    with pytest.raises(GitHubReadError, match="reserve"):
        adapter._request_strict_json("/retry-test", min_remaining_reserve=200)
    assert calls == 1


@pytest.mark.parametrize("bad_total", [None, "0", -1, True])
def test_commit_status_invalid_total_count_marks_incomplete(bad_total) -> None:
    """Missing or invalid total_count in commit status must return incomplete=True."""
    from unittest.mock import MagicMock
    from ghdcbot.adapters.github.rest import GitHubRestAdapter

    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._request_strict_json = MagicMock(
        return_value=({"state": "pending", "total_count": bad_total, "statuses": []}, {})
    )
    state, total, incomplete = adapter.get_commit_status_paginated("org", "repo", "sha1")
    assert state == "pending"
    assert total == 0
    assert incomplete is True


def test_search_quota_headers_do_not_overwrite_core_reserve() -> None:
    """Search API quota headers (X-RateLimit-Resource: search) must not overwrite core reserve."""
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/search/issues":
            return httpx.Response(
                200,
                json={"total_count": 0, "incomplete_results": False, "items": []},
                headers={
                    "X-RateLimit-Resource": "search",
                    "X-RateLimit-Remaining": "29",
                    "X-RateLimit-Reset": "9999999",
                },
            )
        return httpx.Response(
            200,
            json={"ok": True},
            headers={
                "X-RateLimit-Resource": "core",
                "X-RateLimit-Remaining": "1000",
                "X-RateLimit-Reset": "1000",
            },
        )

    adapter = _make_rest_adapter_with_fake_client(handler)
    adapter._request_strict_json("/core1", min_remaining_reserve=200)
    assert adapter._strict_last_rate_limit_remaining == 1000

    # Simulate unguarded search request
    adapter._execute_request_with_retries("GET", "/search/issues", sleep_on_rate_limit=False)
    assert adapter._strict_last_rate_limit_remaining == 1000
    assert adapter._strict_rate_limit_reset_epoch == 1000

    # Guarded core read must still succeed
    data, _ = adapter._request_strict_json("/core2", min_remaining_reserve=200)
    assert data == {"ok": True}


def test_pr_sequence_total_timeout_bounds_workers() -> None:
    """total_timeout_seconds bounds return latency and stops workers from starting later reads."""
    import threading
    import time
    from ghdcbot.adapters.github.rest import GitHubReadError
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    release_review = threading.Event()
    later_read_called = threading.Event()

    class _SlowReviewAdapter(_FakePhase3Adapter):
        def get_pull_request_reviews_paginated(self, owner, repo, pr_number):
            release_review.wait(timeout=2.0)
            return super().get_pull_request_reviews_paginated(owner, repo, pr_number)

        def get_pull_request_check_runs_paginated(self, owner, repo, head_sha):
            later_read_called.set()
            return super().get_pull_request_check_runs_paginated(owner, repo, head_sha)

    service = PRSequenceService(cache=PRSequenceCache())
    adapter = _SlowReviewAdapter(open_pr_count=1)
    start = time.monotonic()
    try:
        with pytest.raises(GitHubReadError, match="timed out"):
            service.get_sequence(adapter, "org", "repo", total_timeout_seconds=0.05)
        elapsed = time.monotonic() - start
        assert elapsed < 0.5
    finally:
        release_review.set()
    time.sleep(0.05)
    assert not later_read_called.is_set()


@pytest.mark.parametrize(
    ("dep_base", "expected_ready"),
    [("main", True), ("feature/other", False)],
)
def test_merged_dependency_must_target_default_branch(dep_base: str, expected_ready: bool) -> None:
    """Only a dependency merged into the repo's default branch satisfies Depends on #N."""
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceService

    class _DepBranchAdapter(_FakePhase3Adapter):
        def get_pull_request_strict(self, owner, repo, pr_number):
            if pr_number == 99:
                return {
                    "number": 99,
                    "state": "closed",
                    "merged": True,
                    "merged_at": "2026-12-01T00:00:00Z",
                    "base": {"ref": dep_base},
                }
            pr = super().get_pull_request_strict(owner, repo, pr_number)
            pr["body"] = "Depends on #99"
            return pr

    service = PRSequenceService(cache=PRSequenceCache())
    res = service.get_sequence(_DepBranchAdapter(open_pr_count=1), "org", "repo")
    if expected_ready:
        assert [p.pr.number for p in res.ready] == [1]
    else:
        assert res.ready == ()
        assert [p.pr.number for p in res.not_ready] == [1]


def test_cache_invalidates_on_same_sha_default_branch_switch() -> None:
    """Switching default branch with the same head SHA must miss both fresh and stale cache."""
    from ghdcbot.engine.pr_sequence import PRSequenceCache, PRSequenceQuotaError, PRSequenceService

    class _BranchSwitchAdapter(_FakePhase3Adapter):
        def __init__(self) -> None:
            super().__init__(head_sha="same_sha", remaining_quota=1000, open_pr_count=1)
            self.branch = "main"

        def get_repository_info(self, owner, repo):
            return {"default_branch": self.branch}

    now_mono = [100.0]
    cache = PRSequenceCache(ttl_seconds=60.0, monotonic_clock=lambda: now_mono[0])
    service = PRSequenceService(cache=cache)
    adapter = _BranchSwitchAdapter()

    r1 = service.get_sequence(adapter, "org", "repo")
    assert r1.default_branch == "main"
    assert r1.cached is False

    # Same SHA, switched default_branch -> fresh lookup must miss and re-fetch for develop
    adapter.branch = "develop"
    r2 = service.get_sequence(adapter, "org", "repo")
    assert r2.default_branch == "develop"
    assert r2.cached is False

    # Expire TTL, drop quota, switch back to main with same SHA -> stale lookup must miss
    now_mono[0] = 200.0
    adapter.remaining_quota = 205
    adapter.branch = "main"
    with pytest.raises(PRSequenceQuotaError, match="try again later"):
        service.get_sequence(adapter, "org", "repo")


def test_non_paginated_strict_reads_honor_reserve() -> None:
    """get_pull_request_strict, get_pull_request_files, and compare_commits enforce reserve."""
    import httpx
    from unittest.mock import MagicMock
    from ghdcbot.adapters.github.rest import GitHubReadError, GitHubRestAdapter

    adapter = GitHubRestAdapter.__new__(GitHubRestAdapter)
    adapter._logger = MagicMock()
    adapter._deadline_local = MagicMock(deadline=None)
    adapter._sync_request_count = 0
    adapter._strict_last_rate_limit_remaining = 200
    adapter._client = MagicMock(
        request=MagicMock(
            side_effect=AssertionError("HTTP request should not be sent when reserve reached")
        )
    )

    with pytest.raises(GitHubReadError, match="reserve"):
        adapter.get_pull_request_strict("org", "repo", 1, min_remaining_reserve=200)
    with pytest.raises(GitHubReadError, match="reserve"):
        adapter.get_pull_request_files("org", "repo", 1, min_remaining_reserve=200)
    with pytest.raises(GitHubReadError, match="reserve"):
        adapter.compare_commits("org", "repo", "main", "sha1", min_remaining_reserve=200)


