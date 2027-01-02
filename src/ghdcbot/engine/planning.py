from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Sequence

from ghdcbot.config.models import IdentityMapping, MergeRoleRuleConfig, MergeRoleRulesConfig, RoleMappingConfig
from ghdcbot.core.interfaces import Storage
from ghdcbot.core.models import DiscordRolePlan, GitHubAssignmentPlan, Score
from ghdcbot.engine.metrics import same_github_user

logger = logging.getLogger("Planning")

# Epoch for "all-time" contribution lookup (repo-contributor roles: any merged PR in stored history)
REPO_CONTRIBUTOR_EPOCH = datetime(2000, 1, 1, tzinfo=timezone.utc)


def repos_with_merged_pr_per_user(
    storage: Storage,
    identity_mappings: Iterable[IdentityMapping],
) -> dict[str, set[str]]:
    """Return, for each verified GitHub user, the set of repo names where they have at least one merged PR.
    Uses all stored contributions (all-time) so that Contributor-X is persistent once earned.
    GitHub usernames are matched case-insensitively (API may return different casing than identity).
    """
    identity_list = list(identity_mappings)
    # Canonical name (from identity) by lowercase, so we key result by same name as mapping.github_user
    github_lower_to_canonical = {m.github_user.strip().lower(): m.github_user for m in identity_list}
    events = storage.list_contributions(REPO_CONTRIBUTOR_EPOCH)
    result: dict[str, set[str]] = {}
    for event in events:
        if event.event_type != "pr_merged" or not event.github_user:
            continue
        key_lower = event.github_user.strip().lower()
        canonical = github_lower_to_canonical.get(key_lower)
        if canonical is not None:
            result.setdefault(canonical, set()).add(event.repo)
    return result


def count_merged_prs_per_user(
    storage: Storage,
    identity_mappings: Iterable[IdentityMapping],
    period_start: datetime,
    period_end: datetime,
) -> dict[str, int]:
    """Count merged PRs per verified GitHub user for the given period.

    Returns a dictionary mapping github_user (canonical from identity) to merged PR count.
    Only counts events for verified users in identity_mappings.
    Uses same case-insensitive normalization as repos_with_merged_pr_per_user.
    """
    identity_list = list(identity_mappings)
    github_lower_to_canonical = {m.github_user.strip().lower(): m.github_user for m in identity_list}
    verified_lower = set(github_lower_to_canonical.keys())

    all_events = storage.list_contributions(period_start)
    merged_pr_counts: dict[str, int] = {}

    for event in all_events:
        if event.event_type != "pr_merged" or not event.github_user:
            continue
        if period_start <= event.created_at <= period_end:
            event_gh_lower = event.github_user.strip().lower()
            if event_gh_lower in verified_lower:
                canonical = github_lower_to_canonical[event_gh_lower]
                merged_pr_counts[canonical] = merged_pr_counts.get(canonical, 0) + 1

    return merged_pr_counts


def plan_merge_based_roles(
    member_roles: dict[str, Sequence[str]],
    merged_pr_counts: dict[str, int],
    identity_mappings: Iterable[IdentityMapping],
    merge_rules: list[MergeRoleRuleConfig],
) -> list[DiscordRolePlan]:
    """Compute promotion-only Discord role plans based on merged PR counts.
    
    Returns only "add" actions (promotion-only). Never removes roles.
    Determines the highest eligible role per user based on merged PR count.
    """
    if not merge_rules:
        return []
    
    # Sort rules by threshold (ascending) for deterministic processing
    sorted_rules = sorted(merge_rules, key=lambda r: r.min_merged_prs)
    
    plans: list[DiscordRolePlan] = []
    for mapping in sorted(identity_mappings, key=lambda m: m.discord_user_id):
        current_roles_lower = {
            role.strip().lower() for role in member_roles.get(mapping.discord_user_id, [])
        }
        merged_count = merged_pr_counts.get(mapping.github_user, 0)
        
        # Find highest eligible role (promotion-only)
        eligible_roles = {
            rule.discord_role
            for rule in sorted_rules
            if merged_count >= rule.min_merged_prs
        }
        
        # Only add roles that user doesn't have yet (promotion-only, case-insensitive)
        roles_to_add = {
            role for role in eligible_roles if role.strip().lower() not in current_roles_lower
        }
        if roles_to_add:
            # Build role -> threshold mapping for selection
            role_threshold_map = {rule.discord_role: rule.min_merged_prs for rule in sorted_rules}
            # Select role with highest threshold value (not alphabetical)
            highest_role = max(roles_to_add, key=lambda r: role_threshold_map.get(r, 0))
            threshold = role_threshold_map[highest_role]
            plans.append(
                DiscordRolePlan(
                    discord_user_id=mapping.discord_user_id,
                    role=highest_role,
                    action="add",
                    reason=f"Merged PR count {merged_count} meets threshold for {highest_role}",
                    source={
                        "github_user": mapping.github_user,
                        "merged_pr_count": merged_count,
                        "threshold": threshold,
                        "decision_reason": "merge_role_rules",
                    },
                )
            )
    
    return plans


def matching_repo_contributor_roles(
    user_repos: Iterable[str],
    repo_contributor_roles: dict[str, str] | None,
) -> tuple[set[str], dict[str, list[str]]]:
    """Match configured repo-contributor roles against a user's merged-PR repos (case-insensitive)."""
    if not repo_contributor_roles:
        return set(), {}
    user_repos_lower = {r.strip().lower() for r in user_repos}
    matched_roles: set[str] = set()
    granting_by_role: dict[str, list[str]] = {}
    for repo_name, role_name in repo_contributor_roles.items():
        if repo_name.strip().lower() in user_repos_lower:
            matched_roles.add(role_name)
            granting_by_role.setdefault(role_name, []).append(repo_name)
    return matched_roles, granting_by_role


def plan_discord_roles(
    member_roles: dict[str, Sequence[str]],
    scores: Sequence[Score],
    identity_mappings: Iterable[IdentityMapping],
    role_mappings: Iterable[RoleMappingConfig],
    storage: Storage | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    merge_role_rules: MergeRoleRulesConfig | None = None,
    repo_contributor_roles: dict[str, str] | None = None,
) -> list[DiscordRolePlan]:
    """Compute Discord role add/remove plans from scores and role thresholds.
    
    If merge_role_rules is enabled, also considers merge-based roles.
    If repo_contributor_roles is set, adds roles per repo where user has a merged PR (all-time).
    Final role per user = score_based | merge_based | repo_contributor_based.
    """
    score_lookup = {score.github_user: score.points for score in scores}
    role_thresholds = sorted(role_mappings, key=lambda r: r.min_score)
    managed_roles_lower = {mapping.discord_role.strip().lower() for mapping in role_thresholds}

    plans: list[DiscordRolePlan] = []
    
    # Materialize identity_mappings into a list to avoid iterator consumption
    identity_list = list(identity_mappings)
    
    # Compute merged PR counts once (if merge-based roles are enabled)
    merged_pr_counts: dict[str, int] = {}
    if (
        merge_role_rules
        and merge_role_rules.enabled
        and merge_role_rules.rules
        and storage is not None
        and period_start is not None
        and period_end is not None
    ):
        merged_pr_counts = count_merged_prs_per_user(
            storage, identity_list, period_start, period_end
        )

    # Compute repos-with-merged-PR per user (if repo-contributor roles are enabled)
    repos_per_user: dict[str, set[str]] = {}
    if repo_contributor_roles and storage is not None:
        repos_per_user = repos_with_merged_pr_per_user(storage, identity_list)
    
    # Compute score-based desired roles
    score_based_roles: dict[str, set[str]] = {}
    merge_based_roles: dict[str, set[str]] = {}
    repo_based_roles: dict[str, set[str]] = {}
    
    for mapping in sorted(identity_list, key=lambda m: m.discord_user_id):
        current_roles = list(member_roles.get(mapping.discord_user_id, []))
        current_roles_lower = {role.strip().lower() for role in current_roles}
        points = score_lookup.get(mapping.github_user, 0)
        
        # Score-based roles
        score_desired = {
            mapping_cfg.discord_role
            for mapping_cfg in role_thresholds
            if points >= mapping_cfg.min_score
        }
        score_based_roles[mapping.discord_user_id] = score_desired
        
        # Merge-based roles (if enabled) - only highest eligible role
        selected_merge_rule = None
        if (
            merge_role_rules
            and merge_role_rules.enabled
            and merge_role_rules.rules
        ):
            merged_count = merged_pr_counts.get(mapping.github_user, 0)
            sorted_merge_rules = sorted(
                merge_role_rules.rules, key=lambda rule: rule.min_merged_prs
            )
            # Find highest eligible role (deterministic: last in sorted rules)
            eligible_merge_rules = [
                rule
                for rule in sorted_merge_rules
                if merged_count >= rule.min_merged_prs
            ]
            # Highest eligible role is the last one (rules sorted by threshold ascending)
            selected_merge_rule = eligible_merge_rules[-1] if eligible_merge_rules else None
            merge_desired = {selected_merge_rule.discord_role} if selected_merge_rule else set()
            merge_based_roles[mapping.discord_user_id] = merge_desired
        else:
            merge_based_roles[mapping.discord_user_id] = set()

        # Repo-contributor roles (if enabled): role per repo where user has at least one merged PR
        repo_contributor_desired, granting_by_role = matching_repo_contributor_roles(
            repos_per_user.get(mapping.github_user, set()),
            repo_contributor_roles,
        )
        repo_based_roles[mapping.discord_user_id] = repo_contributor_desired
        
        # Final desired roles = score | merge | repo-contributor
        score_lower = {r.strip().lower() for r in score_based_roles[mapping.discord_user_id]}
        merge_lower = {r.strip().lower() for r in merge_based_roles[mapping.discord_user_id]}
        repo_lower = {r.strip().lower() for r in repo_based_roles[mapping.discord_user_id]}
        desired_by_lower: dict[str, str] = {}
        for role in sorted(
            score_based_roles[mapping.discord_user_id]
            | merge_based_roles[mapping.discord_user_id]
            | repo_based_roles[mapping.discord_user_id]
        ):
            desired_by_lower.setdefault(role.strip().lower(), role)
        
        # Determine decision reason for each role (case-insensitive against current roles)
        for role_key, role in sorted(
            ((k, v) for k, v in desired_by_lower.items() if k not in current_roles_lower),
            key=lambda item: item[1],
        ):
            # Determine which system granted this role
            score_granted = role_key in score_lower
            merge_granted = role_key in merge_lower
            repo_granted = role_key in repo_lower
            
            if score_granted and merge_granted and repo_granted:
                decision_reason = "score_role_rules,merge_role_rules,repo_contributor_roles"
            elif score_granted and merge_granted:
                decision_reason = "score_role_rules,merge_role_rules"
            elif score_granted and repo_granted:
                decision_reason = "score_role_rules,repo_contributor_roles"
            elif merge_granted and repo_granted:
                decision_reason = "merge_role_rules,repo_contributor_roles"
            elif merge_granted:
                decision_reason = "merge_role_rules"
            elif repo_granted:
                decision_reason = "repo_contributor_roles"
            else:
                decision_reason = "score_role_rules"
            
            # Build source with relevant info
            source: dict[str, Any] = {
                "github_user": mapping.github_user,
                "decision_reason": decision_reason,
            }
            
            if score_granted:
                source["score"] = points
                source["score_threshold"] = next(
                    mapping_cfg.min_score
                    for mapping_cfg in role_thresholds
                    if mapping_cfg.discord_role.strip().lower() == role_key
                    and points >= mapping_cfg.min_score
                )
            
            if merge_granted and selected_merge_rule is not None:
                merged_count = merged_pr_counts.get(mapping.github_user, 0)
                source["merged_pr_count"] = merged_count
                source["merge_threshold"] = selected_merge_rule.min_merged_prs
            
            if repo_granted and repo_contributor_roles:
                # Which repo(s) granted this role (may be multiple repos mapping to same role)
                granting_repos = [
                    repo_name
                    for r_name, repos in granting_by_role.items()
                    if r_name.strip().lower() == role_key
                    for repo_name in repos
                ]
                source["repo"] = granting_repos[0] if len(granting_repos) == 1 else granting_repos
            
            # Reason string for audit/report
            if repo_granted:
                repo_str = source.get("repo", "?")
                repo_display = repo_str if isinstance(repo_str, str) else ", ".join(repo_str)
                reason = f"Merged PR in repo {repo_display} grants role {role}"
            elif merge_granted:
                reason = f"Merged PR count {merged_pr_counts.get(mapping.github_user, 0)} meets threshold for {role}"
            else:
                reason = f"Score {points} meets threshold for {role}"
            
            plans.append(
                DiscordRolePlan(
                    discord_user_id=mapping.discord_user_id,
                    role=role,
                    action="add",
                    reason=reason,
                    source=source,
                )
            )
        
        # Remove roles only if score-based says so; never remove merge-granted or repo-contributor roles
        removal_candidates = sorted(
            {
                role
                for role in current_roles
                if role.strip().lower() in managed_roles_lower
                and role.strip().lower() not in desired_by_lower
            }
        )
        for role in removal_candidates:
            plans.append(
                DiscordRolePlan(
                    discord_user_id=mapping.discord_user_id,
                    role=role,
                    action="remove",
                    reason=f"Score {points} below threshold for {role}",
                    source={
                        "github_user": mapping.github_user,
                        "score": points,
                        "threshold": next(
                            mapping_cfg.min_score
                            for mapping_cfg in role_thresholds
                            if mapping_cfg.discord_role.strip().lower() == role.strip().lower()
                        ),
                        "decision_reason": "score_role_rules",
                    },
                )
            )

    _log_plan_counts("discord_role", plans)
    return plans


def _available_issue_candidates(candidates: list[str], away: set[str]) -> list[str]:
    """Keep rotation order while excluding normalized out-of-office logins."""
    return [user for user in candidates if user.strip().lower() not in away]


def plan_github_assignments(
    issues: Iterable[dict],
    pull_requests: Iterable[dict],
    role_to_github_users: dict[str, list[str]],
    issue_roles: Sequence[str],
    review_roles: Sequence[str],
    *,
    workload_aware: bool = False,
    ooo_github_users: Iterable[str] | None = None,
    existing_review_loads: dict[str, int] | None = None,
    respect_ooo_for_issues: bool = False,
    workload_aware_issue_assignment: bool = False,
    issue_listing_incomplete: bool = False,
) -> list[GitHubAssignmentPlan]:
    """Compute GitHub assignment plans from role-based eligibility."""
    if workload_aware_issue_assignment:
        issues = _deduplicate_issue_snapshot(issues)
    issue_candidates = _eligible_users(role_to_github_users, issue_roles)
    if respect_ooo_for_issues:
        # Reuse the same snapshot for reviews even when given a one-shot iterator.
        away = {
            u.strip().lower() for u in (ooo_github_users or ()) if isinstance(u, str) and u.strip()
        }
        ooo_github_users = away
        issue_candidates = _available_issue_candidates(issue_candidates, away)
        # Existing assignments must not consume a turn in the available rotation.
        if not workload_aware_issue_assignment or issue_listing_incomplete:
            issues = [issue for issue in issues if not issue.get("assignees")]
    review_candidates = _eligible_users(role_to_github_users, review_roles)

    plans: list[GitHubAssignmentPlan] = []
    plans.extend(
        _plan_issue_assignments(
            issues,
            issue_candidates,
            workload_aware=workload_aware_issue_assignment,
            issue_listing_incomplete=issue_listing_incomplete,
        )
    )
    plans.extend(
        _plan_review_requests(
            pull_requests,
            review_candidates,
            workload_aware=workload_aware,
            ooo_github_users=ooo_github_users,
            existing_review_loads=existing_review_loads,
        )
    )

    _log_plan_counts("github_assignment", plans)
    return plans


def _plan_issue_assignments(
    issues: Iterable[dict],
    candidates: list[str],
    *,
    workload_aware: bool = False,
    issue_listing_incomplete: bool = False,
) -> list[GitHubAssignmentPlan]:
    if not candidates:
        return []

    if workload_aware and not issue_listing_incomplete:
        return [
            GitHubAssignmentPlan(
                repo=issue["repo"],
                target_number=issue["number"],
                target_type="issue",
                assignee=assignee,
                action="assign",
                reason="Workload-aware role-based issue assignment",
                source={
                    "eligible_role_users": candidates,
                    "selection_strategy": "workload_aware",
                    "load_metric": "open_issue_assignees_plus_run_plans",
                    "active_issue_load": prior_load,
                },
            )
            for issue, assignee, prior_load in _select_workload_issue_assignments(
                issues, candidates
            )
        ]

    source: dict[str, Any] = {"eligible_role_users": candidates}
    if workload_aware and issue_listing_incomplete:
        source.update(
            {
                "selection_strategy": "round_robin",
                "fallback_reason": "issue_listing_incomplete",
            }
        )
    plans: list[GitHubAssignmentPlan] = []
    for idx, issue in enumerate(sorted(issues, key=_stable_issue_key)):
        # Skip issues that already have assignees (don't overwrite existing assignments)
        assignees = issue.get("assignees", [])
        if assignees:
            continue
        assignee = candidates[idx % len(candidates)]
        plans.append(
            GitHubAssignmentPlan(
                repo=issue["repo"],
                target_number=issue["number"],
                target_type="issue",
                assignee=assignee,
                action="assign",
                reason="Role-based issue assignment",
                source=source.copy(),
            )
        )
    return plans


def _deduplicate_issue_snapshot(issues: Iterable[dict]) -> list[dict]:
    """Merge overlapping pages without mutating the input rows.

    Keep every observed assignee so a stale unassigned copy cannot create a new
    target. Workload counting subsequently deduplicates these logins per issue.
    """
    unique: dict[tuple[str, int], dict] = {}
    for issue in issues:
        key = (issue["repo"].strip().lower(), issue["number"])
        if key not in unique:
            unique[key] = {**issue, "assignees": list(issue.get("assignees") or ())}
        else:
            unique[key]["assignees"].extend(issue.get("assignees") or ())
    return list(unique.values())


def _select_workload_issue_assignments(
    issues: Iterable[dict], candidates: list[str]
) -> list[tuple[dict, str, int]]:
    """Balance new issues using the complete open-issue snapshot and this run's plans.

    Eligibility (including optional OOO exclusion) is resolved by the caller. Logins
    are compared case-insensitively; multi-assignee issues count once per person.
    """
    canonical: dict[str, str] = {}
    for user in sorted(candidates):
        if user.strip():
            canonical.setdefault(user.strip().lower(), user.strip())
    if not canonical:
        return []

    issue_list = sorted(issues, key=_stable_issue_key)
    loads = dict.fromkeys(canonical, 0)
    for issue in issue_list:
        assignees: set[str] = set()
        for entry in issue.get("assignees") or ():
            login = entry.get("login") if isinstance(entry, dict) else entry
            if isinstance(login, str) and login.strip():
                assignees.add(login.strip().lower())
        for login in assignees & loads.keys():
            loads[login] += 1

    selections: list[tuple[dict, str, int]] = []
    for issue in issue_list:
        if issue.get("assignees"):
            continue
        login = min(loads, key=lambda user: (loads[user], user))
        selections.append((issue, canonical[login], loads[login]))
        loads[login] += 1
    return selections


def _extract_requested_reviewer_logins(pr: dict) -> list[str]:
    raw = pr.get("requested_reviewers") or []
    logins: list[str] = []
    for entry in raw:
        if isinstance(entry, dict):
            login = entry.get("login")
            if isinstance(login, str) and login.strip():
                logins.append(login.strip())
        elif isinstance(entry, str) and entry.strip():
            logins.append(entry.strip())
    return logins


def _has_existing_review_requests(pr: dict) -> bool:
    """True when a PR already has pending individual or team review requests."""
    if _extract_requested_reviewer_logins(pr):
        return True
    if pr.get("has_requested_teams"):
        return True
    return bool(pr.get("requested_teams"))


def _select_workload_review_assignments(
    pull_requests: Iterable[dict],
    candidates: list[str],
    *,
    ooo_github_users: Iterable[str] | None = None,
    existing_review_loads: dict[str, int] | None = None,
) -> tuple[list[tuple[dict, str, int]], int]:
    """Run one workload-aware review selection pass, returning (selections, excluded_ooo_count)."""
    if not candidates:
        return [], 0

    pr_list = list(pull_requests)
    ooo_lower = {u.strip().lower() for u in (ooo_github_users or ()) if isinstance(u, str) and u.strip()}
    available_candidates = [u for u in candidates if u.strip().lower() not in ooo_lower]
    excluded_ooo_count = len(
        {
            u.strip().lower()
            for u in candidates
            if isinstance(u, str) and u.strip() and u.strip().lower() in ooo_lower
        }
    )
    if not available_candidates:
        return [], excluded_ooo_count

    loads: dict[str, int] = {
        k.strip().lower(): max(0, int(v))
        for k, v in (existing_review_loads or {}).items()
        if isinstance(k, str) and k.strip()
    }
    for pr in pr_list:
        for reviewer in _extract_requested_reviewer_logins(pr):
            key = reviewer.lower()
            loads[key] = loads.get(key, 0) + 1

    selections: list[tuple[dict, str, int]] = []
    for pr in sorted(pr_list, key=_stable_pr_key):
        if pr.get("draft") or _has_existing_review_requests(pr):
            continue
        reviewer = _select_reviewer_by_load(available_candidates, loads, pr.get("author"))
        if reviewer is None:
            continue
        rev_key = reviewer.strip().lower()
        prior_load = loads.get(rev_key, 0)
        loads[rev_key] = prior_load + 1
        selections.append((pr, reviewer, prior_load))
    return selections, excluded_ooo_count


def _plan_review_requests(
    pull_requests: Iterable[dict],
    candidates: list[str],
    *,
    workload_aware: bool = False,
    ooo_github_users: Iterable[str] | None = None,
    existing_review_loads: dict[str, int] | None = None,
) -> list[GitHubAssignmentPlan]:
    if not workload_aware:
        if not candidates:
            return []
        plans: list[GitHubAssignmentPlan] = []
        for idx, pr in enumerate(sorted(pull_requests, key=_stable_pr_key)):
            author = pr.get("author")
            non_author = [user for user in candidates if not same_github_user(user, author)]
            if not non_author:
                continue
            reviewer = non_author[idx % len(non_author)]
            plans.append(
                GitHubAssignmentPlan(
                    repo=pr["repo"],
                    target_number=pr["number"],
                    target_type="pull_request",
                    assignee=reviewer,
                    action="request_review",
                    reason="Role-based review assignment",
                    source={
                        "eligible_role_users": candidates,
                        "author": author,
                        "selection_strategy": "round_robin",
                    },
                )
            )
        return plans

    selections, excluded_ooo_count = _select_workload_review_assignments(
        pull_requests,
        candidates,
        ooo_github_users=ooo_github_users,
        existing_review_loads=existing_review_loads,
    )
    return [
        GitHubAssignmentPlan(
            repo=pr["repo"],
            target_number=pr["number"],
            target_type="pull_request",
            assignee=reviewer,
            action="request_review",
            reason="Workload-aware role-based review assignment",
            source={
                "eligible_role_users": candidates,
                "author": pr.get("author"),
                "selection_strategy": "workload_aware",
                "active_review_load": prior_load,
                "excluded_ooo_count": excluded_ooo_count,
            },
        )
        for pr, reviewer, prior_load in selections
    ]


def _eligible_users(
    role_to_github_users: dict[str, list[str]],
    roles: Sequence[str],
) -> list[str]:
    eligible: list[str] = []
    for role in roles:
        eligible.extend(role_to_github_users.get(role, []))
    return sorted(set(eligible))


def _select_reviewer_by_load(
    candidates: list[str],
    loads: dict[str, int],
    author: str | None,
) -> str | None:
    if not candidates:
        return None
    # GitHub logins are case-insensitive, and role mappings keep the case they were typed in.
    ordered = [user for user in candidates if not same_github_user(user, author)]
    if not ordered:
        return None
    return min(ordered, key=lambda user: (loads.get(user.strip().lower(), 0), user.strip().lower()))


def _stable_issue_key(issue: dict) -> tuple:
    return (issue.get("repo", ""), issue.get("number", 0))


def _stable_pr_key(pr: dict) -> tuple:
    return (pr.get("repo", ""), pr.get("number", 0))


def _log_plan_counts(label: str, plans: list) -> None:
    if not plans:
        logger.info("No plan changes required", extra={"plan": label})
        return
    logger.info("Planned actions", extra={"plan": label, "count": len(plans)})
