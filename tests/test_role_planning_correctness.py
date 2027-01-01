from ghdcbot.config.models import IdentityMapping, RoleMappingConfig
from ghdcbot.core.models import Score
from ghdcbot.engine.planning import plan_discord_roles


def test_role_planning_add_remove_noop() -> None:
    member_roles = {"1": ["Contributor"], "2": ["Contributor"], "3": ["Mentor"]}
    identity_mappings = [
        IdentityMapping(github_user="alice", discord_user_id="1"),
        IdentityMapping(github_user="bob", discord_user_id="2"),
        IdentityMapping(github_user="carol", discord_user_id="3"),
    ]
    scores = [
        Score(github_user="alice", period_start=_dt(0), period_end=_dt(1), points=5),
        Score(github_user="bob", period_start=_dt(0), period_end=_dt(1), points=15),
        Score(github_user="carol", period_start=_dt(0), period_end=_dt(1), points=60),
    ]
    role_mappings = [
        RoleMappingConfig(discord_role="Contributor", min_score=10),
        RoleMappingConfig(discord_role="Mentor", min_score=50),
    ]

    plans = plan_discord_roles(member_roles, scores, identity_mappings, role_mappings)

    assert any(plan.discord_user_id == "1" and plan.action == "remove" for plan in plans)
    assert not any(plan.discord_user_id == "2" for plan in plans)
    assert any(plan.discord_user_id == "3" and plan.action == "add" for plan in plans)


def test_role_planning_case_insensitive_noop_and_removal() -> None:
    member_roles = {"1": ["contributor"], "2": ["Contributor"], "3": ["mentor"]}
    identity_mappings = [
        IdentityMapping(github_user="alice", discord_user_id="1"),
        IdentityMapping(github_user="bob", discord_user_id="2"),
        IdentityMapping(github_user="carol", discord_user_id="3"),
    ]
    scores = [
        Score(github_user="alice", period_start=_dt(0), period_end=_dt(1), points=15),
        Score(github_user="bob", period_start=_dt(0), period_end=_dt(1), points=15),
        Score(github_user="carol", period_start=_dt(0), period_end=_dt(1), points=5),
    ]
    role_mappings = [
        RoleMappingConfig(discord_role="Contributor", min_score=10),
        RoleMappingConfig(discord_role="Mentor", min_score=50),
    ]

    plans = plan_discord_roles(member_roles, scores, identity_mappings, role_mappings)

    assert not any(plan.discord_user_id in {"1", "2"} for plan in plans)
    assert any(
        plan.discord_user_id == "3" and plan.action == "remove" and plan.role == "mentor"
        for plan in plans
    )


def test_plan_merge_based_roles_case_insensitive_noop() -> None:
    from ghdcbot.config.models import MergeRoleRuleConfig
    from ghdcbot.engine.planning import plan_merge_based_roles

    plans = plan_merge_based_roles(
        member_roles={"1": ["contributor"]},
        merged_pr_counts={"alice": 3},
        identity_mappings=[IdentityMapping(github_user="alice", discord_user_id="1")],
        merge_rules=[MergeRoleRuleConfig(discord_role="Contributor", min_merged_prs=1)],
    )
    assert plans == []


def test_apply_discord_roles_case_insensitive_no_duplicate_grant_or_dm() -> None:
    from unittest.mock import MagicMock

    from ghdcbot.core.modes import MutationPolicy, RunMode
    from ghdcbot.engine.orchestrator import apply_discord_roles

    writer = MagicMock()
    writer.add_role = MagicMock(return_value=True)
    writer.remove_role = MagicMock(return_value=True)
    writer.send_dm = MagicMock(return_value=True)

    scores = [Score(github_user="alice", period_start=_dt(0), period_end=_dt(1), points=50)]
    mappings = [IdentityMapping(github_user="alice", discord_user_id="123")]
    thresholds = [RoleMappingConfig(discord_role="Contributor", min_score=10)]
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)

    for _ in range(3):
        apply_discord_roles(
            discord_writer=writer,
            identity_mappings=mappings,
            scores=scores,
            role_mappings=thresholds,
            member_roles={"123": ["contributor"]},
            policy=policy,
        )

    assert writer.add_role.call_count == 0
    assert writer.remove_role.call_count == 0
    assert writer.send_dm.call_count == 0


def test_apply_discord_roles_case_insensitive_removes_below_threshold() -> None:
    from unittest.mock import MagicMock

    from ghdcbot.core.modes import MutationPolicy, RunMode
    from ghdcbot.engine.orchestrator import apply_discord_roles

    writer = MagicMock()
    writer.remove_role = MagicMock(return_value=True)
    scores = [Score(github_user="alice", period_start=_dt(0), period_end=_dt(1), points=0)]
    mappings = [IdentityMapping(github_user="alice", discord_user_id="123")]
    thresholds = [RoleMappingConfig(discord_role="Contributor", min_score=10)]
    policy = MutationPolicy(mode=RunMode.ACTIVE, github_write_allowed=False, discord_write_allowed=True)

    apply_discord_roles(
        discord_writer=writer,
        identity_mappings=mappings,
        scores=scores,
        role_mappings=thresholds,
        member_roles={"123": ["contributor"]},
        policy=policy,
    )

    writer.remove_role.assert_called_once_with("123", "contributor")


def test_resolve_role_id_prefers_exact_match_over_case_insensitive() -> None:
    from unittest.mock import MagicMock

    from ghdcbot.adapters.discord.api import DiscordApiAdapter

    adapter = DiscordApiAdapter.__new__(DiscordApiAdapter)
    adapter._list_roles = MagicMock(
        return_value=(
            [
                {"id": "1", "name": "Contributor"},
                {"id": "2", "name": "contributor"},
            ],
            True,
        )
    )

    assert adapter._resolve_role_id("contributor") == "2"
    assert adapter._resolve_role_id("Contributor") == "1"
    assert adapter._resolve_role_id("CONTRIBUTOR") == "1"


def test_plan_discord_roles_retains_selected_merge_rule_threshold_with_case_variants(
    monkeypatch,
) -> None:
    from ghdcbot.config.models import MergeRoleRuleConfig, MergeRoleRulesConfig

    monkeypatch.setattr(
        "ghdcbot.engine.planning.count_merged_prs_per_user",
        lambda *_args, **_kwargs: {"alice": 5},
    )

    plans = plan_discord_roles(
        member_roles={"1": []},
        scores=[],
        identity_mappings=[IdentityMapping(github_user="alice", discord_user_id="1")],
        role_mappings=[],
        storage=object(),
        period_start=_dt(0),
        period_end=_dt(1),
        merge_role_rules=MergeRoleRulesConfig(
            enabled=True,
            rules=[
                MergeRoleRuleConfig(discord_role="Contributor", min_merged_prs=1),
                MergeRoleRuleConfig(discord_role="contributor", min_merged_prs=5),
            ],
        ),
    )

    assert len(plans) == 1
    assert plans[0].role == "contributor"
    assert plans[0].action == "add"
    assert plans[0].source["merge_threshold"] == 5


def _dt(days: int):
    from datetime import datetime, timedelta, timezone

    return datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=days)
