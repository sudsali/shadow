"""Contract tests for the reusable workflow adopters call."""
from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/shadow-review.yml"
MODEL_VARS = ("BEDROCK_MODEL_ID", "BEDROCK_REPORTER_MODEL_ID", "BEDROCK_CRITIC_MODEL_ID", "BEDROCK_ISSUE_MODEL_ID")


def test_model_env_is_a_plain_secret_passthrough():
    doc = yaml.safe_load(WORKFLOW.read_text())
    seen = {}
    for job in doc["jobs"].values():
        for step in job.get("steps", []):
            for name in MODEL_VARS:
                if name in (step.get("env") or {}):
                    seen[name] = step["env"][name]
    # Any fallback makes the env non-empty, which silently overrides .shadow.yml `models:`.
    assert seen == {name: "${{ secrets.%s }}" % name for name in MODEL_VARS}


def test_every_job_moves_shadow_out_of_the_workspace():
    # The analyze tools search the workspace; Shadow's checkout must not be in it.
    doc = yaml.safe_load(WORKFLOW.read_text())
    for name, job in doc["jobs"].items():
        runs = [s.get("run", "") for s in job.get("steps", [])]
        if any("shadow-bot-runtime" in str(s.get("with", {}).get("path", "")) for s in job.get("steps", [])):
            assert any('mv shadow-bot-runtime "$RUNNER_TEMP/' in r for r in runs), name


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def _steps(kind):
    return [s for job in _jobs().values() for s in job.get("steps", []) if kind in str(s.get("uses", ""))]


def test_no_checkout_takes_the_pr_head():
    # pull_request_target runs with secrets, so only Shadow's own ref may be checked out explicitly.
    for step in _steps("actions/checkout"):
        ref = str((step.get("with") or {}).get("ref", ""))
        assert ref in ("", "${{ inputs.shadow_ref }}"), ref
        assert (step.get("with") or {}).get("persist-credentials") is False


def test_every_action_is_pinned_to_a_commit_sha():
    import re
    uses = [s["uses"] for job in _jobs().values() for s in job.get("steps", []) if "uses" in s]
    assert uses and all(re.search(r"@[0-9a-f]{40}$", u.split(" ")[0]) for u in uses), uses


def test_job_permissions_are_exact():
    # analyze holds AWS (id-token) but only reads GitHub; act writes GitHub but gets no AWS role.
    jobs = _jobs()
    assert jobs["analyze"]["permissions"] == {
        "actions": "read", "checks": "read", "contents": "read", "id-token": "write",
        "issues": "read", "pull-requests": "read", "statuses": "read"}
    assert jobs["act"]["permissions"] == {"contents": "read", "issues": "write", "pull-requests": "write"}


def test_no_event_expression_reaches_a_shell_line():
    for job in _jobs().values():
        for step in job.get("steps", []):
            assert "github.event" not in str(step.get("run", "")), step.get("name")


def test_auto_approve_looks_through_every_open_pr():
    # `pulls.list` returns one page; on a busy repo the PR for the commit can sit past it and approval silently no-ops.
    text = (WORKFLOW.parents[2] / "examples/auto-approve.yml").read_text()
    assert "github.paginate(github.rest.pulls.list" in text and "per_page: 30" not in text


def test_auto_approve_reads_every_ci_run_and_needs_the_newest_to_pass():
    # Page one can miss the CI run, and any older green run must not outvote a newer red or pending one.
    text = (WORKFLOW.parents[2] / "examples/auto-approve.yml").read_text()
    assert "github.paginate(github.rest.actions.listWorkflowRunsForRepo" in text
    assert "ciRuns[0].conclusion !== 'success'" in text
    assert "status: 'completed'" not in text


def test_auto_approve_pins_the_approval_to_the_checked_commit():
    # Without commit_id the review lands on the latest head, so a push after the checks would be approved unreviewed.
    text = (WORKFLOW.parents[2] / "examples/auto-approve.yml").read_text()
    call = text[text.index("pulls.createReview"):]
    assert "commit_id: sha" in call[:call.index("});")]


def test_blocked_url_hosts_reach_both_jobs_from_a_caller_variable():
    # Both jobs run the sanitizer, and the host list is the caller's setting, never a literal in this repo.
    for name, job in _jobs().items():
        values = [s["env"]["BOT_BLOCKED_URL_HOSTS"] for s in job.get("steps", [])
                  if "BOT_BLOCKED_URL_HOSTS" in (s.get("env") or {})]
        assert values == ["${{ vars.SHADOW_BLOCKED_URL_HOSTS }}"], name


def test_kill_switch_gates_every_job_and_the_auto_approve_example():
    # SHADOW_DISABLED=true is the only fleet-wide stop that does not depend on Bedrock, so no job may skip the check.
    for name, job in _jobs().items():
        assert job.get("if") == "${{ vars.SHADOW_DISABLED != 'true' }}", name
    example = yaml.safe_load((WORKFLOW.parents[2] / "examples/auto-approve.yml").read_text())
    assert example["jobs"]["approve"]["if"].startswith("vars.SHADOW_DISABLED != 'true' && ")
    assert example["jobs"]["emit"]["needs"] == "approve"


def test_pr_review_switch_reads_the_caller_variable():
    env = {k: v for s in _jobs()["analyze"]["steps"] for k, v in (s.get("env") or {}).items()}
    assert env["BOT_AGENT_PIPELINE"] == "${{ vars.BOT_AGENT_PIPELINE || '1' }}"


ROOT = Path(__file__).resolve().parents[2]


def test_every_runtime_install_checks_hashes():
    for wf in (WORKFLOW, ROOT / ".github/workflows/ci.yml"):
        runs = [s.get("run", "") for job in yaml.safe_load(wf.read_text())["jobs"].values() for s in job.get("steps", [])]
        installs = [line for r in runs for line in r.splitlines() if "pip install" in line and "requirements.txt" in line]
        assert installs and all("--require-hashes" in l and "--only-binary=:all:" in l for l in installs), wf.name  # sdists run build scripts at install


def test_requirements_pin_and_hash_every_package_including_transitive_ones():
    lock = (ROOT / "requirements.txt").read_text().replace("\\\n", " ")
    entries = [e.split() for e in lock.splitlines() if e.strip() and not e.lstrip().startswith("#")]
    assert len(entries) > 3  # direct dependencies alone would leave the transitive ones floating
    for name, *hashes in entries:
        assert "==" in name and hashes and all(h.startswith("--hash=sha256:") for h in hashes), name
    direct = [l.split("==")[0].lower() for l in (ROOT / "requirements.in").read_text().splitlines() if "==" in l]
    assert all(any(e[0].split("==")[0].lower() == d for e in entries) for d in direct)


def test_a_known_vulnerability_fails_ci():
    steps = [s for job in yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"].values() for s in job.get("steps", [])]
    audit = [s for s in steps if "pip-audit -r requirements.txt" in s.get("run", "")]
    assert audit and not any(s.get("continue-on-error") for s in audit)
