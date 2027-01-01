"""Regression tests for the /open-prs command cooldown decorator (#266)."""

import ast
from pathlib import Path


def _get_run_bot_commands(bot_path: Path) -> dict[str, ast.AsyncFunctionDef]:
    tree = ast.parse(bot_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "run_bot":
            return {
                stmt.name: stmt
                for stmt in node.body
                if isinstance(stmt, ast.AsyncFunctionDef)
            }
    raise AssertionError("run_bot not found in bot.py")


def _extract_cooldown_args(func: ast.AsyncFunctionDef) -> tuple[float, float] | None:
    for dec in func.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        target = dec.func
        if (
            isinstance(target, ast.Attribute)
            and target.attr == "cooldown"
            and len(dec.args) >= 2
        ):
            rate = ast.literal_eval(dec.args[0])
            per = ast.literal_eval(dec.args[1])
            return (float(rate), float(per))
    return None


def test_open_prs_cmd_has_30s_cooldown_matching_pr_list_cmd() -> None:
    bot_path = Path(__file__).resolve().parents[1] / "src" / "ghdcbot" / "bot.py"
    commands = _get_run_bot_commands(bot_path)

    open_prs_cd = _extract_cooldown_args(commands["open_prs_cmd"])
    pr_list_cd = _extract_cooldown_args(commands["pr_list_cmd"])

    assert open_prs_cd == (1.0, 30.0)
    assert open_prs_cd == pr_list_cd
