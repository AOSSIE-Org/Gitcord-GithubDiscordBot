import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sync-pr-labels.yml"

RUNNER_SCRIPT = r"""
const payload = JSON.parse(process.argv[1]);
const outputs = {};
const calls = [];
const issues = payload.issues || {};
const labelsByNumber = {};

labelsByNumber[String(payload.prNumber)] = new Set(payload.initialLabels);
for (const [number, entry] of Object.entries(issues)) {
  const names = (entry.labels || []).map((label) =>
    typeof label === 'string' ? label : label.name
  );
  labelsByNumber[String(number)] = new Set(names);
}

const getLabelSet = (number) => {
  const key = String(number);
  if (!labelsByNumber[key]) {
    labelsByNumber[key] = new Set();
  }
  return labelsByNumber[key];
};

const core = {
  setOutput(key, value) {
    outputs[key] = String(value);
  },
  error(message) {
    console.error(message);
  },
};

const context = {
  repo: { owner: 'AOSSIE-Org', repo: 'Gitcord-GithubDiscordBot' },
  payload: {
    action: payload.action,
    pull_request: {
      number: payload.prNumber,
      body: payload.body,
    },
  },
};

const github = {
  rest: {
    issues: {
      async get({ issue_number }) {
        calls.push({ method: 'issues.get', issue_number });
        const key = String(issue_number);
        if (!(key in issues)) {
          const err = new Error(`Not Found: #${issue_number}`);
          err.status = 404;
          throw err;
        }
        const entry = issues[key];
        if (entry.error) {
          const err = new Error(entry.error);
          err.status = entry.status ?? 500;
          throw err;
        }
        const data = {
          labels: Array.from(getLabelSet(issue_number)).map((name) => ({ name })),
        };
        if (entry.isPullRequest) {
          data.pull_request = {};
        }
        return { data };
      },
      async addLabels({ issue_number, labels }) {
        calls.push({ method: 'issues.addLabels', issue_number, labels });
        const target = getLabelSet(issue_number);
        for (const label of labels) {
          target.add(label);
        }
      },
      async removeLabel({ issue_number, name }) {
        calls.push({ method: 'issues.removeLabel', issue_number, name });
        if (payload.removeLabelError) {
          const err = new Error(payload.removeLabelError.message);
          err.status = payload.removeLabelError.status;
          throw err;
        }
        const target = getLabelSet(issue_number);
        if (!target.has(name)) {
          const err = new Error('Label does not exist');
          err.status = 404;
          throw err;
        }
        target.delete(name);
      },
    },
  },
};

const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;

(async () => {
  const extractFn = new AsyncFunction('github', 'context', 'core', 'process', payload.extractScript);
  await extractFn(github, context, core, { env: {} });

  const issueNumber = outputs.issue_number || '';
  if (issueNumber !== '') {
    const applyFn = new AsyncFunction('github', 'context', 'core', 'process', payload.applyScript);
    await applyFn(github, context, core, { env: { ISSUE_NUMBER: issueNumber } });
  } else {
    const markFn = new AsyncFunction('github', 'context', 'core', 'process', payload.markScript);
    await markFn(github, context, core, { env: {} });
  }

  if (outputs.issue_resolved === 'true') {
    const removeFn = new AsyncFunction('github', 'context', 'core', 'process', payload.removeScript);
    await removeFn(github, context, core, { env: {} });
  }

  const allLabels = {};
  for (const [key, set] of Object.entries(labelsByNumber)) {
    allLabels[key] = Array.from(set).sort();
  }

  console.log(JSON.stringify({
    outputs,
    calls,
    labels: allLabels[String(payload.prNumber)],
    allLabels,
  }));
})().catch((err) => {
  console.error(err.message);
  process.exit(1);
});
"""


def _load_step_scripts() -> tuple[str, str, str, str]:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    steps = {step["name"]: step for step in workflow["jobs"]["sync-labels"]["steps"]}
    return (
        steps["Extract linked issue number"]["with"]["script"],
        steps["Apply issue-based labels"]["with"]["script"],
        steps["Mark no issue linked"]["with"]["script"],
        steps["Remove no-issue-linked label"]["with"]["script"],
    )


def _run_issue_label_steps(
    *,
    action: str,
    body: str | None,
    initial_labels: list[str],
    issues: dict[str, dict] | None = None,
    pr_number: int = 42,
    remove_label_error: dict | None = None,
) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute workflow github-script steps")

    extract_script, apply_script, mark_script, remove_script = _load_step_scripts()
    payload = {
        "action": action,
        "prNumber": pr_number,
        "body": body,
        "initialLabels": initial_labels,
        "issues": issues or {},
        "removeLabelError": remove_label_error,
        "extractScript": extract_script,
        "applyScript": apply_script,
        "markScript": mark_script,
        "removeScript": remove_script,
    }
    return subprocess.run(
        [node, "-e", RUNNER_SCRIPT, json.dumps(payload)],
        capture_output=True,
        text=True,
        check=False,
    )


def _parse_output(result: subprocess.CompletedProcess[str]) -> dict:
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_workflow_yaml_and_conditions() -> None:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    on_block = workflow.get("on", workflow.get(True))
    assert on_block["pull_request_target"]["types"] == [
        "opened",
        "reopened",
        "synchronize",
        "edited",
    ]
    assert workflow["concurrency"] == {
        "group": "sync-pr-labels-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
    step_list = workflow["jobs"]["sync-labels"]["steps"]
    step_names = [step["name"] for step in step_list]
    steps = {step["name"]: step for step in step_list}

    assert (
        steps["Apply issue-based labels"]["if"] == "steps.extract-issue.outputs.issue_number != ''"
    )
    assert steps["Mark no issue linked"]["if"] == "steps.extract-issue.outputs.issue_number == ''"
    assert (
        steps["Apply issue-based labels"]["env"]["ISSUE_NUMBER"]
        == "${{ steps.extract-issue.outputs.issue_number }}"
    )
    assert (
        steps["Remove no-issue-linked label"]["if"]
        == "steps.apply-issue-labels.outputs.issue_resolved == 'true'"
    )
    assert step_names.index("Remove no-issue-linked label") > step_names.index("Label sync summary")
    assert step_names.index("Label sync summary") > step_names.index(
        "Apply contributor-based labels"
    )
    assert step_names.index("Apply contributor-based labels") > step_names.index(
        "Apply PR size label"
    )
    assert step_names.index("Apply PR size label") > step_names.index("Apply file-based labels")


def test_open_pr_without_issue_adds_no_issue_linked() -> None:
    result = _run_issue_label_steps(
        action="opened",
        body="Updates documentation formatting.",
        initial_labels=["documentation"],
    )
    data = _parse_output(result)
    assert data["outputs"]["issue_number"] == ""
    assert data["labels"] == ["documentation", "no-issue-linked"]


def test_edit_pr_with_valid_issue_removes_no_issue_linked() -> None:
    opened = _run_issue_label_steps(
        action="opened",
        body="Initial PR description",
        initial_labels=["frontend"],
    )
    opened_labels = _parse_output(opened)["labels"]
    assert "no-issue-linked" in opened_labels

    edited = _run_issue_label_steps(
        action="edited",
        body="Fixes #123",
        initial_labels=opened_labels,
        issues={"123": {"labels": [{"name": "bug"}]}},
    )
    data = _parse_output(edited)
    assert data["outputs"]["issue_number"] == "123"
    assert data["outputs"]["issue_resolved"] == "true"
    assert data["labels"] == ["bug", "frontend"]
    assert "no-issue-linked" not in data["labels"]
    assert data["allLabels"]["123"] == ["bug"]
    remove_calls = [c for c in data["calls"] if c["method"] == "issues.removeLabel"]
    assert remove_calls == [
        {"method": "issues.removeLabel", "issue_number": 42, "name": "no-issue-linked"}
    ]


def test_open_pr_with_valid_issue_does_not_add_no_issue_linked() -> None:
    result = _run_issue_label_steps(
        action="opened",
        body="Closes #456",
        initial_labels=["python"],
        issues={"456": {"labels": [{"name": "enhancement"}]}},
    )
    data = _parse_output(result)
    assert data["outputs"]["issue_number"] == "456"
    assert data["labels"] == ["enhancement", "python"]
    assert "no-issue-linked" not in data["labels"]


def test_remove_absent_no_issue_linked_does_not_fail() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Resolves #789",
        initial_labels=["tests"],
        issues={"789": {"labels": []}},
    )
    data = _parse_output(result)
    assert data["labels"] == ["tests"]
    remove_calls = [c for c in data["calls"] if c["method"] == "issues.removeLabel"]
    assert remove_calls == [
        {"method": "issues.removeLabel", "issue_number": 42, "name": "no-issue-linked"}
    ]


def test_unrelated_labels_preserved_when_removing_no_issue_linked() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Fixes #321",
        initial_labels=["no-issue-linked", "size/S", "ci-cd", "good first issue"],
        issues={"321": {"labels": [{"name": "bug"}]}},
    )
    data = _parse_output(result)
    assert data["labels"] == ["bug", "ci-cd", "good first issue", "size/S"]


def test_unresolved_issue_does_not_remove_no_issue_linked() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Fixes #99999",
        initial_labels=["no-issue-linked", "documentation"],
        issues={},
    )
    data = _parse_output(result)
    assert data["labels"] == ["documentation", "no-issue-linked"]
    assert "issue_resolved" not in data["outputs"]
    assert not any(c["method"] == "issues.removeLabel" for c in data["calls"])


def test_pr_reference_does_not_copy_labels_or_remove_no_issue_linked() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Fixes #123",
        initial_labels=["no-issue-linked", "documentation"],
        issues={"123": {"isPullRequest": True, "labels": [{"name": "bug"}]}},
    )
    data = _parse_output(result)
    assert data["outputs"]["issue_number"] == "123"
    assert "issue_resolved" not in data["outputs"]
    assert data["labels"] == ["documentation", "no-issue-linked"]
    assert not any(c["method"] == "issues.addLabels" for c in data["calls"])
    assert not any(c["method"] == "issues.removeLabel" for c in data["calls"])


def test_linked_issue_with_no_issue_linked_does_not_affect_pr_remove_target() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Fixes #321",
        initial_labels=["frontend"],
        issues={"321": {"labels": [{"name": "no-issue-linked"}]}},
    )
    data = _parse_output(result)
    assert data["allLabels"]["321"] == ["no-issue-linked"]
    assert data["labels"] == ["frontend"]
    remove_calls = [c for c in data["calls"] if c["method"] == "issues.removeLabel"]
    assert remove_calls == [
        {"method": "issues.removeLabel", "issue_number": 42, "name": "no-issue-linked"}
    ]


def test_non_404_remove_error_fails_step() -> None:
    result = _run_issue_label_steps(
        action="edited",
        body="Fixes #123",
        initial_labels=["no-issue-linked"],
        issues={"123": {"labels": [{"name": "bug"}]}},
        remove_label_error={"status": 500, "message": "Internal Server Error"},
    )
    assert result.returncode != 0
    assert "Internal Server Error" in result.stderr
