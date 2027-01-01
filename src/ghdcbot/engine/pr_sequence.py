"""Pure sequencing, dependency, and readiness logic for /pr-sequence."""

from __future__ import annotations

import heapq
import inspect
import re
import threading
import time
from collections import OrderedDict, defaultdict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

from ghdcbot.adapters.github.rest import GitHubReadError
from ghdcbot.engine.pr_context import current_review_states
from ghdcbot.engine.pr_status import _compute_ci_status

MAX_PRS = 25
MAX_FILES_PER_PR = 100
MAX_EXTERNAL_DEPS = 20
MAX_CONCURRENT_REQUESTS = 5
RATE_LIMIT_RESERVE = 200
CACHE_TTL_SECONDS = 60.0
CACHE_MAX_ENTRIES = 64

# Global concurrency cap across all repositories and concurrent callers.
_GLOBAL_GITHUB_SEMAPHORE = threading.Semaphore(MAX_CONCURRENT_REQUESTS)


class PRSequenceQuotaError(RuntimeError):
    """Raised when remaining GitHub quota is too low to run safely."""

_DEPENDENCY_PATTERN = re.compile(
    r"(?i)\b(?:depends\s+on|blocked\s+by)\s+#([0-9]+)\b"
)
_FAILING_CHECK_CONCLUSIONS = frozenset(
    {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
)


@dataclass(frozen=True)
class PRSequenceInput:
    """Normalized PR metadata used by the pure sequencing engine."""

    number: int
    title: str
    html_url: str
    author: str
    created_at: datetime
    draft: bool = False
    base_ref: str = ""
    default_branch: str = ""
    behind_base: bool = False
    mergeable: bool | None = True
    mergeable_state: str | None = "clean"
    check_runs: tuple[dict[str, Any], ...] = ()
    commit_status_state: str | None = None
    commit_status_total_count: int | None = None
    ci_incomplete: bool = False
    reviews: tuple[dict[str, Any], ...] = ()
    reviews_incomplete: bool = False
    changed_files: frozenset[str] = field(default_factory=frozenset)
    files_truncated: bool = False
    body: str | None = None


@dataclass(frozen=True)
class PRSequenceItem:
    """A ready PR placed in the suggested merge order."""

    pr: PRSequenceInput
    rank: int
    approvals: int
    reasons: tuple[str, ...]
    shared_with: tuple[int, ...] = ()


@dataclass(frozen=True)
class PRNotReadyItem:
    """A PR excluded from the merge order with its primary blocker reason."""

    pr: PRSequenceInput
    reason: str


@dataclass(frozen=True)
class PRSequenceResult:
    """Complete sequencing output for one repository."""

    ready: tuple[PRSequenceItem, ...]
    not_ready: tuple[PRNotReadyItem, ...]
    prs_truncated: bool = False
    files_truncated: bool = False
    incomplete: bool = False
    cached: bool = False
    stale: bool = False
    checked_at: datetime | None = None
    default_branch: str = ""
    default_branch_sha: str = ""


def parse_pr_dependencies(body: str | None, *, self_number: int | None = None) -> tuple[int, ...]:
    """Extract unique referenced PR numbers from ``Depends on #N`` / ``Blocked by #N``."""
    if not isinstance(body, str) or not body.strip():
        return ()
    seen: set[int] = set()
    deps: list[int] = []
    for match in _DEPENDENCY_PATTERN.finditer(body):
        raw_digits = match.group(1)
        if len(raw_digits) > 9:
            continue
        dep_num = int(raw_digits)
        if dep_num <= 0 or (self_number is not None and dep_num == self_number):
            continue
        if dep_num not in seen:
            seen.add(dep_num)
            deps.append(dep_num)
    return tuple(deps)


def compute_effective_ci_status(
    check_runs: Sequence[dict[str, Any]],
    commit_status_state: str | None = None,
    commit_status_total_count: int | None = None,
) -> str:
    """Combine GitHub check runs (via ``_compute_ci_status``) and commit status state.

    Returns one of: ``"failing"``, ``"pending"``, ``"passing"``, ``"unknown"``.
    When ``commit_status_total_count == 0``, a ``"pending"`` combined status is ignored.
    A passing commit status never overrides a failing or pending check run.
    """
    runs_list = list(check_runs)
    conclusions = [str(cr.get("conclusion") or "").strip().lower() for cr in runs_list]
    if any(c in _FAILING_CHECK_CONCLUSIONS for c in conclusions):
        check_ci = "failing"
    else:
        check_ci = _compute_ci_status(runs_list)

    status_norm = (commit_status_state or "").strip().lower()
    if commit_status_total_count == 0 and status_norm == "pending":
        status_norm = ""

    if check_ci == "failing" or status_norm in {"failure", "error"}:
        return "failing"
    if check_ci == "pending" or status_norm == "pending":
        return "pending"
    if any(c == "stale" for c in conclusions):
        return "unknown"
    if check_ci == "passing":
        return "passing"
    if check_ci == "unknown" and status_norm == "success":
        return "passing"
    return "unknown"


def count_current_approvals(reviews: Sequence[dict[str, Any]]) -> tuple[int, bool]:
    """Return ``(approvals_count, has_changes_requested)`` using ``current_review_states``."""
    states = current_review_states(list(reviews))
    approvals = sum(1 for state in states if state == "APPROVED")
    changes_requested = any(state == "CHANGES_REQUESTED" for state in states)
    return approvals, changes_requested


def classify_pr_readiness(pr: PRSequenceInput) -> str | None:
    """Return ``None`` if ``pr`` is ready to merge, or a human-readable blocker reason."""
    if pr.default_branch and pr.base_ref and pr.base_ref != pr.default_branch:
        return f"Targets {pr.base_ref} instead of {pr.default_branch}"
    if pr.draft:
        return "Draft PR"
    if pr.mergeable is False or (pr.mergeable_state or "").strip().lower() == "dirty":
        return "Merge conflict"
    if pr.mergeable is None:
        return "Mergeability pending"

    if pr.reviews_incomplete:
        return "Needs checking"

    approvals, changes_requested = count_current_approvals(pr.reviews)
    if changes_requested:
        return "Changes requested"
    if approvals < 1:
        return "Needs review"

    if pr.ci_incomplete:
        return "Needs checking"

    ci_status = compute_effective_ci_status(
        pr.check_runs,
        pr.commit_status_state,
        pr.commit_status_total_count,
    )
    if ci_status == "failing":
        return "CI checks failing"
    if ci_status == "pending":
        return "CI checks pending"
    if ci_status == "unknown":
        return "Needs checking"

    return None


def plan_pr_sequence(
    prs: Sequence[PRSequenceInput],
    *,
    dependency_states: Mapping[int, str] | None = None,
    prs_truncated: bool = False,
) -> PRSequenceResult:
    """Partition PRs into Ready vs Not Ready and compute a deterministic merge order."""
    ext_states = dependency_states or {}
    pr_by_num = {pr.number: pr for pr in prs}
    deps_by_num = {
        pr.number: parse_pr_dependencies(pr.body, self_number=pr.number)
        for pr in prs
    }

    not_ready_reasons: dict[int, str] = {}
    ready_nums: set[int] = set()

    for pr in prs:
        blocker = classify_pr_readiness(pr)
        if blocker is not None:
            not_ready_reasons[pr.number] = blocker
            continue

        ext_blocker = _external_dependency_blocker(
            deps_by_num[pr.number],
            open_pr_nums=pr_by_num.keys(),
            ext_states=ext_states,
        )
        if ext_blocker is not None:
            not_ready_reasons[pr.number] = ext_blocker
            continue

        ready_nums.add(pr.number)

    # Propagate blockers from not-ready open dependencies until fixed point.
    changed = True
    while changed:
        changed = False
        for num in list(ready_nums):
            for dep in deps_by_num[num]:
                if dep in not_ready_reasons:
                    ready_nums.remove(num)
                    not_ready_reasons[num] = f"Blocked by #{dep}"
                    changed = True
                    break

    # Build dependency DAG among remaining ready PRs.
    dependents: dict[int, list[int]] = defaultdict(list)
    in_degree: dict[int, int] = {num: 0 for num in ready_nums}
    approvals_map = {
        num: count_current_approvals(pr_by_num[num].reviews)[0]
        for num in ready_nums
    }

    for num in ready_nums:
        for dep in deps_by_num[num]:
            if dep in ready_nums:
                dependents[dep].append(num)
                in_degree[num] += 1

    # Priority-queue Kahn's topological sort.
    heap: list[tuple[int, int, datetime, int]] = []
    for num, deg in in_degree.items():
        if deg == 0:
            pr = pr_by_num[num]
            heapq.heappush(
                heap,
                (-approvals_map[num], len(pr.changed_files), pr.created_at, pr.number),
            )

    ordered_nums: list[int] = []
    while heap:
        _, _, _, num = heapq.heappop(heap)
        ordered_nums.append(num)
        for dep_target in dependents[num]:
            in_degree[dep_target] -= 1
            if in_degree[dep_target] == 0:
                target_pr = pr_by_num[dep_target]
                heapq.heappush(
                    heap,
                    (
                        -approvals_map[dep_target],
                        len(target_pr.changed_files),
                        target_pr.created_at,
                        target_pr.number,
                    ),
                )

    # Any remaining ready PRs are in or blocked by a dependency cycle.
    emitted = set(ordered_nums)
    for num in sorted(ready_nums - emitted):
        not_ready_reasons[num] = "Circular dependency"

    ready_items = _build_ready_items(ordered_nums, pr_by_num, deps_by_num, approvals_map)
    not_ready_items = tuple(
        PRNotReadyItem(pr=pr_by_num[num], reason=not_ready_reasons[num])
        for num in sorted(not_ready_reasons)
    )
    any_files_truncated = any(pr.files_truncated for pr in prs)
    any_incomplete = any(pr.ci_incomplete or pr.reviews_incomplete for pr in prs)

    return PRSequenceResult(
        ready=ready_items,
        not_ready=not_ready_items,
        prs_truncated=prs_truncated,
        files_truncated=any_files_truncated,
        incomplete=any_incomplete,
    )


def _external_dependency_blocker(
    deps: Sequence[int],
    *,
    open_pr_nums: Any,
    ext_states: Mapping[int, str],
) -> str | None:
    for dep in deps:
        if dep in open_pr_nums:
            continue
        state = (ext_states.get(dep) or "unknown").strip().lower()
        if state == "merged":
            continue
        if state == "closed_unmerged":
            return f"Blocked by #{dep} (closed without merging)"
        return f"Blocked by #{dep} (status unknown)"
    return None


def _build_ready_items(
    ordered_nums: list[int],
    pr_by_num: Mapping[int, PRSequenceInput],
    deps_by_num: Mapping[int, tuple[int, ...]],
    approvals_map: Mapping[int, int],
) -> tuple[PRSequenceItem, ...]:
    items: list[PRSequenceItem] = []
    ordered_set = set(ordered_nums)
    for rank, num in enumerate(ordered_nums, start=1):
        pr = pr_by_num[num]
        approvals = approvals_map[num]
        reasons: list[str] = [f"{approvals} approval{'s' if approvals != 1 else ''}"]

        satisfied_deps = [d for d in deps_by_num[num] if d not in ordered_set or d in ordered_nums[: rank - 1]]
        if satisfied_deps:
            dep_str = ", ".join(f"#{d}" for d in satisfied_deps)
            reasons.append(f"Depends on {dep_str}")

        shared_with: list[int] = []
        if pr.changed_files:
            for other_num in ordered_nums:
                if other_num == num:
                    continue
                if pr.changed_files & pr_by_num[other_num].changed_files:
                    shared_with.append(other_num)
            if shared_with:
                refs = ", ".join(f"#{o}" for o in shared_with[:3])
                reasons.append(f"Shared files with {refs}")

        if pr.behind_base and pr.default_branch:
            reasons.append(f"Behind {pr.default_branch} (update branch first)")
        if pr.files_truncated:
            reasons.append(f"{MAX_FILES_PER_PR}+ files (partial)")

        items.append(
            PRSequenceItem(
                pr=pr,
                rank=rank,
                approvals=approvals,
                reasons=tuple(reasons),
                shared_with=tuple(shared_with),
            )
        )
    return tuple(items)


def _parse_pr_datetime(raw: object) -> datetime:
    if isinstance(raw, datetime):
        return raw
    text = str(raw or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return datetime.fromtimestamp(0, tz=UTC)


def _call_with_semaphore(
    semaphore: threading.Semaphore,
    fn: Callable[..., Any],
    *args: Any,
    deadline_mono: float | None = None,
    **kwargs: Any,
) -> Any:
    if deadline_mono is not None:
        rem = deadline_mono - time.monotonic()
        if rem <= 0 or not semaphore.acquire(timeout=rem):
            raise GitHubReadError("PR sequence fetch timed out")
    else:
        semaphore.acquire()
    try:
        return fn(*args, **kwargs)
    finally:
        semaphore.release()


def _run_pool_with_deadline(
    items: Sequence[Any],
    worker_fn: Callable[[Any], Any],
    *,
    max_workers: int,
    deadline_mono: float | None,
) -> list[Any]:
    results: list[Any] = []
    pool = ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(items))))
    timed_out = False
    try:
        futures = [pool.submit(worker_fn, item) for item in items]
        wait_timeout = (
            max(0.001, deadline_mono - time.monotonic())
            if deadline_mono is not None
            else None
        )
        try:
            for fut in as_completed(futures, timeout=wait_timeout):
                results.append(fut.result())
        except TimeoutError as exc:
            timed_out = True
            for fut in futures:
                fut.cancel()
            raise GitHubReadError("PR sequence fetch timed out") from exc
    finally:
        pool.shutdown(wait=not timed_out, cancel_futures=timed_out)
    return results


def _supports_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return name in sig.parameters


def fetch_repo_pr_sequence_inputs(
    github_adapter: Any,
    owner: str,
    repo: str,
    *,
    default_branch: str | None = None,
    pre_listed_open_prs: tuple[list[dict[str, Any]], bool] | None = None,
    max_prs: int = MAX_PRS,
    max_files: int = MAX_FILES_PER_PR,
    max_external_deps: int = MAX_EXTERNAL_DEPS,
    max_workers: int = MAX_CONCURRENT_REQUESTS,
    min_remaining_reserve: int = RATE_LIMIT_RESERVE,
    request_semaphore: threading.Semaphore | None = None,
    total_timeout_seconds: float | None = None,
) -> tuple[list[PRSequenceInput], dict[int, str], bool, str]:
    """Fetch PR inputs and external dependency states for ``owner/repo``.

    Returns ``(pr_inputs, dependency_states, prs_truncated, resolved_default_branch)``.
    Raises ``GitHubReadError`` if any repo-level or critical read fails.
    """
    sem = request_semaphore or _GLOBAL_GITHUB_SEMAPHORE
    deadline_mono = (
        time.monotonic() + max(0.0, total_timeout_seconds)
        if total_timeout_seconds is not None
        else None
    )

    def _bounded_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        if deadline_mono is None:
            return _call_with_semaphore(sem, fn, *args, **kwargs)
        rem = deadline_mono - time.monotonic()
        if rem <= 0:
            raise GitHubReadError("PR sequence fetch timed out")
        req_deadline = getattr(github_adapter, "request_deadline", None)
        ctx = req_deadline(rem) if callable(req_deadline) else nullcontext()
        with ctx:
            return _call_with_semaphore(sem, fn, *args, deadline_mono=deadline_mono, **kwargs)

    resolved_branch = default_branch
    if not resolved_branch:
        repo_meta = _bounded_call(github_adapter.get_repository_info, owner, repo)
        resolved_branch = str(repo_meta.get("default_branch") or "").strip()
        if not resolved_branch:
            raise GitHubReadError(f"Missing default_branch for {owner}/{repo}")

    if pre_listed_open_prs is not None:
        open_prs, prs_truncated = pre_listed_open_prs
    else:
        open_prs, prs_truncated = _bounded_call(
            github_adapter.list_repo_open_pull_requests, owner, repo, limit=max_prs
        )
    if not open_prs:
        return [], {}, prs_truncated, resolved_branch

    def _reserve_kwargs(fn: Callable[..., Any]) -> dict[str, Any]:
        return (
            {"min_remaining_reserve": min_remaining_reserve}
            if _supports_kwarg(fn, "min_remaining_reserve")
            else {}
        )

    def _fetch_one(summary: dict[str, Any]) -> PRSequenceInput:
        pr_number = int(summary["number"])
        pr_kwargs = _reserve_kwargs(github_adapter.get_pull_request_strict)
        pr_detail = _bounded_call(
            github_adapter.get_pull_request_strict, owner, repo, pr_number, **pr_kwargs
        )
        head_sha = str(((pr_detail.get("head") or {}).get("sha")) or "")
        base_ref = str(((pr_detail.get("base") or {}).get("ref")) or "")

        rev_kwargs = _reserve_kwargs(github_adapter.get_pull_request_reviews_paginated)
        reviews, reviews_incomplete = _bounded_call(
            github_adapter.get_pull_request_reviews_paginated,
            owner,
            repo,
            pr_number,
            **rev_kwargs,
        )
        cr_kwargs = _reserve_kwargs(github_adapter.get_pull_request_check_runs_paginated)
        check_runs, cr_incomplete = (
            _bounded_call(
                github_adapter.get_pull_request_check_runs_paginated,
                owner,
                repo,
                head_sha,
                **cr_kwargs,
            )
            if head_sha
            else ([], True)
        )
        st_kwargs = _reserve_kwargs(github_adapter.get_commit_status_paginated)
        status_state, status_total, status_incomplete = (
            _bounded_call(
                github_adapter.get_commit_status_paginated,
                owner,
                repo,
                head_sha,
                **st_kwargs,
            )
            if head_sha
            else (None, 0, True)
        )
        files_kwargs = _reserve_kwargs(github_adapter.get_pull_request_files)
        files, files_truncated = _bounded_call(
            github_adapter.get_pull_request_files,
            owner,
            repo,
            pr_number,
            limit=max_files,
            **files_kwargs,
        )

        behind_base = False
        if head_sha and base_ref == resolved_branch:
            cmp_kwargs = _reserve_kwargs(github_adapter.compare_commits)
            cmp_data = _bounded_call(
                github_adapter.compare_commits,
                owner,
                repo,
                resolved_branch,
                head_sha,
                **cmp_kwargs,
            )
            behind_by = cmp_data.get("behind_by")
            behind_base = isinstance(behind_by, int) and behind_by > 0

        # Re-read PR head SHA after review & CI reads so a concurrent push doesn't mix heads.
        head_changed = False
        if head_sha:
            pr_after = _bounded_call(
                github_adapter.get_pull_request_strict, owner, repo, pr_number, **pr_kwargs
            )
            head_sha_after = str(((pr_after.get("head") or {}).get("sha")) or "")
            if head_sha_after and head_sha_after != head_sha:
                head_changed = True

        raw_created = pr_detail.get("created_at") or summary.get("created_at")
        created_dt = _parse_pr_datetime(raw_created)
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=UTC)

        return PRSequenceInput(
            number=pr_number,
            title=str(pr_detail.get("title") or summary.get("title") or ""),
            html_url=str(pr_detail.get("html_url") or summary.get("html_url") or ""),
            author=str(((pr_detail.get("user") or {}).get("login")) or "unknown"),
            created_at=created_dt,
            draft=bool(pr_detail.get("draft", False)),
            base_ref=base_ref,
            default_branch=resolved_branch,
            behind_base=behind_base,
            mergeable=pr_detail.get("mergeable"),
            mergeable_state=pr_detail.get("mergeable_state"),
            check_runs=tuple(check_runs),
            commit_status_state=status_state,
            commit_status_total_count=status_total,
            ci_incomplete=cr_incomplete or status_incomplete or head_changed,
            reviews=tuple(reviews),
            reviews_incomplete=reviews_incomplete or head_changed,
            changed_files=frozenset(files),
            files_truncated=files_truncated,
            body=pr_detail.get("body"),
        )

    workers = max(1, min(max_workers, len(open_prs)))
    pr_inputs: list[PRSequenceInput] = _run_pool_with_deadline(
        open_prs, _fetch_one, max_workers=workers, deadline_mono=deadline_mono
    )

    open_nums = {pr.number for pr in pr_inputs}
    external_deps: list[int] = []
    seen_ext: set[int] = set()
    for pr in sorted(pr_inputs, key=lambda p: p.number):
        for dep in parse_pr_dependencies(pr.body, self_number=pr.number):
            if dep not in open_nums and dep not in seen_ext:
                seen_ext.add(dep)
                external_deps.append(dep)

    dependency_states: dict[int, str] = {}
    deps_to_fetch = external_deps[:max_external_deps]
    for dep in external_deps[max_external_deps:]:
        dependency_states[dep] = "unknown"

    if deps_to_fetch:
        dep_kwargs = _reserve_kwargs(github_adapter.get_pull_request_strict)

        def _fetch_dep(dep_num: int) -> tuple[int, str]:
            try:
                dep_pr = _bounded_call(
                    github_adapter.get_pull_request_strict, owner, repo, dep_num, **dep_kwargs
                )
            except GitHubReadError as exc:
                if exc.status_code == 404:
                    return dep_num, "unknown"
                raise
            if dep_pr.get("merged_at") or dep_pr.get("merged") is True:
                dep_base = str(((dep_pr.get("base") or {}).get("ref")) or "").strip()
                if dep_base == resolved_branch:
                    return dep_num, "merged"
                return dep_num, "unknown"
            state = str(dep_pr.get("state") or "").strip().lower()
            if state == "closed":
                return dep_num, "closed_unmerged"
            if state == "open":
                return dep_num, "open"
            return dep_num, "unknown"

        for d_num, d_state in _run_pool_with_deadline(
            deps_to_fetch,
            _fetch_dep,
            max_workers=min(workers, len(deps_to_fetch)),
            deadline_mono=deadline_mono,
        ):
            dependency_states[d_num] = d_state

    return pr_inputs, dependency_states, prs_truncated, resolved_branch


@dataclass(frozen=True)
class _CacheEntry:
    stored_monotonic: float
    default_branch_sha: str
    result: PRSequenceResult


class PRSequenceCache:
    """Thread-safe bounded TTL cache keyed by ``(org.lower(), repo.lower())``."""

    def __init__(
        self,
        *,
        ttl_seconds: float = CACHE_TTL_SECONDS,
        max_entries: int = CACHE_MAX_ENTRIES,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = monotonic_clock or time.monotonic
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()

    def get_fresh(
        self,
        org: str,
        repo: str,
        *,
        default_branch_sha: str,
        default_branch: str | None = None,
    ) -> PRSequenceResult | None:
        key = (org.lower(), repo.lower())
        now = self._clock()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.default_branch_sha != default_branch_sha:
                return None
            if default_branch is not None and entry.result.default_branch != default_branch:
                return None
            if (now - entry.stored_monotonic) >= self._ttl_seconds:
                return None
            self._entries.move_to_end(key)
            return replace(entry.result, cached=True, stale=False)

    def get_matching_sha(
        self,
        org: str,
        repo: str,
        *,
        default_branch_sha: str,
        default_branch: str | None = None,
    ) -> PRSequenceResult | None:
        key = (org.lower(), repo.lower())
        with self._lock:
            entry = self._entries.get(key)
            if entry is None or entry.default_branch_sha != default_branch_sha:
                return None
            if default_branch is not None and entry.result.default_branch != default_branch:
                return None
            self._entries.move_to_end(key)
            return replace(entry.result, cached=True, stale=True)

    def set(
        self,
        org: str,
        repo: str,
        *,
        default_branch_sha: str,
        result: PRSequenceResult,
    ) -> None:
        if result.incomplete:
            return
        key = (org.lower(), repo.lower())
        now = self._clock()
        with self._lock:
            self._entries[key] = _CacheEntry(
                stored_monotonic=now,
                default_branch_sha=default_branch_sha,
                result=result,
            )
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)


class PRSequenceService:
    """Thread-safe coordinator with TTL cache, SHA check, quota guard, and in-flight sharing."""

    def __init__(
        self,
        *,
        cache: PRSequenceCache | None = None,
        rate_limit_reserve: int = RATE_LIMIT_RESERVE,
        max_prs: int = MAX_PRS,
        max_files: int = MAX_FILES_PER_PR,
        max_external_deps: int = MAX_EXTERNAL_DEPS,
        request_semaphore: threading.Semaphore | None = None,
        utc_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._cache = cache or PRSequenceCache()
        self._rate_limit_reserve = rate_limit_reserve
        self._max_prs = max_prs
        self._max_files = max_files
        self._max_external_deps = max_external_deps
        self._semaphore = request_semaphore or _GLOBAL_GITHUB_SEMAPHORE
        self._utc_clock = utc_clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._in_flight: dict[tuple[str, str], Future[PRSequenceResult]] = {}

    def get_sequence(
        self,
        github_adapter: Any,
        owner: str,
        repo: str,
        *,
        total_timeout_seconds: float | None = None,
    ) -> PRSequenceResult:
        """Return PR merge sequence for ``owner/repo``, sharing concurrent fetches."""
        key = (owner.lower(), repo.lower())
        is_leader = False
        with self._lock:
            fut = self._in_flight.get(key)
            if fut is None:
                fut = Future()
                self._in_flight[key] = fut
                is_leader = True

        if not is_leader:
            try:
                return fut.result(timeout=total_timeout_seconds)
            except TimeoutError as exc:
                raise GitHubReadError("PR sequence fetch timed out") from exc

        try:
            result = self._execute_fetch(
                github_adapter,
                owner,
                repo,
                total_timeout_seconds=total_timeout_seconds,
            )
        except BaseException as exc:
            fut.set_exception(exc)
            raise
        else:
            fut.set_result(result)
            return result
        finally:
            with self._lock:
                self._in_flight.pop(key, None)

    def _execute_fetch(
        self,
        github_adapter: Any,
        owner: str,
        repo: str,
        *,
        total_timeout_seconds: float | None = None,
    ) -> PRSequenceResult:
        deadline_mono = (
            time.monotonic() + max(0.0, total_timeout_seconds)
            if total_timeout_seconds is not None
            else None
        )
        req_deadline = getattr(github_adapter, "request_deadline", None)
        outer_ctx = (
            req_deadline(total_timeout_seconds)
            if total_timeout_seconds is not None and callable(req_deadline)
            else nullcontext()
        )
        with outer_ctx:
            repo_meta = _call_with_semaphore(
                self._semaphore, github_adapter.get_repository_info, owner, repo
            )
            default_branch = str(repo_meta.get("default_branch") or "").strip()
            if not default_branch:
                raise GitHubReadError(f"Missing default_branch for {owner}/{repo}")

            head_sha = _call_with_semaphore(
                self._semaphore, github_adapter.get_branch_head_sha, owner, repo, default_branch
            )

            fresh = self._cache.get_fresh(
                owner, repo, default_branch_sha=head_sha, default_branch=default_branch
            )
            if fresh is not None:
                return fresh

            open_prs, prs_truncated = _call_with_semaphore(
                self._semaphore,
                github_adapter.list_repo_open_pull_requests,
                owner,
                repo,
                limit=self._max_prs,
            )

            if not open_prs:
                checked_at = self._utc_clock()
                empty_result = PRSequenceResult(
                    ready=(),
                    not_ready=(),
                    prs_truncated=prs_truncated,
                    files_truncated=False,
                    incomplete=False,
                    cached=False,
                    stale=False,
                    checked_at=checked_at,
                    default_branch=default_branch,
                    default_branch_sha=head_sha,
                )
                self._cache.set(owner, repo, default_branch_sha=head_sha, result=empty_result)
                return empty_result

            # Worst-case single-page cost (7/PR + external deps) plus per-request reserve guard.
            estimated_run_cost = 7 * len(open_prs) + self._max_external_deps
            rate_info = _call_with_semaphore(self._semaphore, github_adapter.get_rate_limit_info)
            remaining = rate_info.get("remaining")
            if remaining is not None and remaining < (estimated_run_cost + self._rate_limit_reserve):
                stale = self._cache.get_matching_sha(
                    owner, repo, default_branch_sha=head_sha, default_branch=default_branch
                )
                if stale is not None:
                    return stale
                raise PRSequenceQuotaError(
                    "GitHub API quota is low — please try again later."
                )

            remaining_budget = (
                max(0.0, deadline_mono - time.monotonic())
                if deadline_mono is not None
                else None
            )
            try:
                pr_inputs, dep_states, prs_truncated, _ = fetch_repo_pr_sequence_inputs(
                    github_adapter,
                    owner,
                    repo,
                    default_branch=default_branch,
                    pre_listed_open_prs=(open_prs, prs_truncated),
                    max_prs=self._max_prs,
                    max_files=self._max_files,
                    max_external_deps=self._max_external_deps,
                    min_remaining_reserve=self._rate_limit_reserve,
                    request_semaphore=self._semaphore,
                    total_timeout_seconds=remaining_budget,
                )
            except GitHubReadError as exc:
                if exc.rate_limited:
                    stale = self._cache.get_matching_sha(
                        owner, repo, default_branch_sha=head_sha, default_branch=default_branch
                    )
                    if stale is not None:
                        return stale
                    raise PRSequenceQuotaError(
                        "GitHub API quota is low — please try again later."
                    ) from exc
                raise
        planned = plan_pr_sequence(
            pr_inputs,
            dependency_states=dep_states,
            prs_truncated=prs_truncated,
        )
        checked_at = self._utc_clock()
        result = replace(
            planned,
            checked_at=checked_at,
            default_branch=default_branch,
            default_branch_sha=head_sha,
        )
        if not result.incomplete:
            self._cache.set(owner, repo, default_branch_sha=head_sha, result=result)
        return result


EMBED_SAFE_BUDGET = 5800
_FIELD_VALUE_LIMIT = 1024


def _format_bounded_lines(lines: Sequence[str], *, max_chars: int = _FIELD_VALUE_LIMIT) -> tuple[str, int]:
    """Pack as many lines as fit within ``max_chars``; return ``(text, omitted_count)``."""
    if not lines:
        return "", 0
    kept: list[str] = []
    used = 0
    for idx, line in enumerate(lines):
        extra = len(line) + (1 if kept else 0)
        # Reserve room for an omission footer if more lines remain.
        remaining_after = len(lines) - (idx + 1)
        reserve = 32 if remaining_after > 0 else 0
        if used + extra + reserve > max_chars:
            omitted = len(lines) - len(kept)
            if kept:
                kept.append(f"...and {omitted} more PR(s) omitted.")
            else:
                kept.append(line[: max_chars - 32] + f"\n...and {omitted - 1} more PR(s) omitted.")
            return "\n".join(kept), omitted
        kept.append(line)
        used += extra
    return "\n".join(kept), 0


def build_pr_sequence_embed(
    result: PRSequenceResult,
    *,
    org: str,
    repo: str,
) -> dict[str, Any]:
    """Format a ``PRSequenceResult`` into a Discord embed dict within Discord size limits."""
    from ghdcbot.engine.notifications import _sanitize_discord_title

    notices: list[str] = []
    if result.stale:
        notices.append("Older cached result (GitHub quota low)")
    elif result.cached:
        notices.append("Cached result")
    if result.prs_truncated:
        notices.append(f"Partial: capped at {MAX_PRS} open PRs")
    if result.files_truncated:
        notices.append(f"Partial: capped at {MAX_FILES_PER_PR} files per PR")
    if result.incomplete:
        notices.append("Incomplete: some PR checks/reviews could not be fully read")

    checked_str = (
        result.checked_at.strftime("%Y-%m-%d %H:%M UTC")
        if result.checked_at is not None
        else "just now"
    )
    desc_parts = [
        f"Repository: `{org}/{repo}`",
    ]
    if notices:
        desc_parts.append("⚠️ **Notice:** " + " | ".join(notices))
    desc_parts.append("_Suggestion only — review logical dependencies before merging._")
    description = "\n".join(desc_parts)

    fields: list[dict[str, Any]] = [
        {
            "name": "Target Branch",
            "value": f"`{result.default_branch or 'default'}`",
            "inline": True,
        },
        {
            "name": "PR Summary",
            "value": f"**{len(result.ready)}** ready / **{len(result.not_ready)}** not ready",
            "inline": True,
        },
        {
            "name": "Checked At",
            "value": checked_str,
            "inline": True,
        },
    ]
    total_omitted = 0

    if not result.ready and not result.not_ready:
        fields.append(
            {
                "name": "📋 Open Pull Requests",
                "value": "No open pull requests found.",
                "inline": False,
            }
        )
        color = 0x95A5A6
    else:
        if result.ready:
            ready_lines = [
                f"**{item.rank}.** [#{item.pr.number}]({item.pr.html_url}) "
                f"**{_sanitize_discord_title(item.pr.title)}**\n"
                f"↳ {' • '.join(item.reasons)}"
                for item in result.ready
            ]
            ready_val, omitted_ready = _format_bounded_lines(ready_lines)
            total_omitted += omitted_ready
            fields.append(
                {
                    "name": f"✅ Suggested order ({len(result.ready)})",
                    "value": ready_val,
                    "inline": False,
                }
            )
            color = 0x2ECC71
        else:
            fields.append(
                {
                    "name": "✅ Suggested order (0)",
                    "value": "No PRs are currently ready to merge.",
                    "inline": False,
                }
            )
            color = 0xE67E22

        if result.not_ready:
            nr_lines = [
                f"• [#{item.pr.number}]({item.pr.html_url}) "
                f"**{_sanitize_discord_title(item.pr.title)}** — {item.reason}"
                for item in result.not_ready
            ]
            nr_val, omitted_nr = _format_bounded_lines(nr_lines)
            total_omitted += omitted_nr
            fields.append(
                {
                    "name": f"⏸️ Not ready ({len(result.not_ready)})",
                    "value": nr_val,
                    "inline": False,
                }
            )

    title = f"🔀 PR Merge Sequence — {repo}"
    footer_text = "Gitcord Automation Engine • Read-only suggestion"
    if total_omitted > 0:
        footer_text = f"{total_omitted} PR(s) omitted due to Discord embed limits • {footer_text}"

    # Enforce aggregate 5800-char embed budget.
    total_chars = len(title) + len(description) + len(footer_text) + sum(
        len(f["name"]) + len(f["value"]) for f in fields
    )
    if total_chars > EMBED_SAFE_BUDGET and fields:
        excess = total_chars - EMBED_SAFE_BUDGET
        last_val = fields[-1]["value"]
        keep = max(64, len(last_val) - excess - 40)
        fields[-1]["value"] = last_val[:keep].rstrip() + "\n...truncated to fit embed limit."

    return {
        "title": title,
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {"text": footer_text},
    }
