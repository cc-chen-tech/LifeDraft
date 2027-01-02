"""Execute release gate JavaScript against controlled GitHub API responses."""

import json
import os
from pathlib import Path
import subprocess

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("accounts", ["", "READER01,READER02"])
def test_production_applies_and_revokes_memberships_independently(tmp_path, accounts):
    deploy = _release_workflow("deploy-production.yml")["jobs"]["deploy"]
    step = next(s for s in deploy["steps"] if s["name"] == "Deploy via Docker Compose")
    # Run the deployed .env writer without invoking SSH or any deploy commands.
    script = step["run"].split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    env = {key: "test" for key in (
        "MINIMAX_API_KEY", "STORY_TTS_PROVIDER", "MINIMAX_TTS_MODEL", "STORY_TTS_AUTO_READ_DEFAULT_ENABLED",
        "ENABLE_DAILY_TIMELINE_V2", "ENABLE_DAILY_WORLD_PROJECTION_V1", "MINIMAX_TIMEOUT_SECONDS",
        "IMAGE_API_KEY", "IMAGE_API_BASE_URL", "IMAGE_MODEL", "TEXT_TO_IMAGE_MODELS", "IMAGE_EDIT_MODELS",
    )}
    env["PATH"] = os.environ["PATH"]
    env["STORY_SLEEP_MEMBER_PUBLIC_IDS"] = accounts
    imports = "" if accounts else "AUTHOR01"
    env["STORY_IMPORT_MEMBER_PUBLIC_IDS"] = imports
    path = tmp_path / ".env"
    path.write_text("STORY_SLEEP_MEMBER_PUBLIC_IDS=PREVIOUS\nSTORY_VIDEO_MEMBER_PUBLIC_IDS=VIDEO001\n"
                    "STORY_IMPORT_MEMBER_PUBLIC_IDS=PREVIOUS\n")
    subprocess.run(["python3", "-c", script], cwd=tmp_path, env=env, check=True, timeout=10)
    rows = path.read_text().splitlines()
    assert f"STORY_SLEEP_MEMBER_PUBLIC_IDS={accounts}" in rows
    assert "STORY_SLEEP_MEMBER_PUBLIC_IDS=PREVIOUS" not in rows
    assert "STORY_VIDEO_MEMBER_PUBLIC_IDS=VIDEO001" in rows
    assert f"STORY_IMPORT_MEMBER_PUBLIC_IDS={imports}" in rows
    assert "STORY_IMPORT_MEMBER_PUBLIC_IDS=PREVIOUS" not in rows


def test_member_lists_are_validated_before_remote_assignment():
    deploy = _release_workflow("deploy-production.yml")["jobs"]["deploy"]
    step = next(s for s in deploy["steps"] if s["name"] == "Deploy via Docker Compose")
    for name in ("STORY_IMPORT_MEMBER_PUBLIC_IDS", "STORY_SLEEP_MEMBER_PUBLIC_IDS"):
        assert name in step["env"]
        guard = step["run"].split("# Only comma-separated")[1].split("\n", 1)[1].split("MINIMAX_API_KEY_B64=")[0]
        assert subprocess.run(["bash", "-c", guard], env={name: "USER0001,USER0002"}).returncode == 0
        assert subprocess.run(["bash", "-c", guard], env={name: "USER0001;invalid"}).returncode != 0


@pytest.mark.parametrize(
    "requested,workflow_head,main_sha,allowed,expected_sha",
    [
        ("a" * 40, None, "a" * 40, True, "a" * 40),
        ("a" * 40, None, "b" * 40, False, None),
        ("", "a" * 40, "a" * 40, True, "a" * 40),
        ("", None, "b" * 40, True, "b" * 40),
    ],
)
def test_deploy_resolver_only_accepts_current_main_candidate(
    requested, workflow_head, main_sha, allowed, expected_sha
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    script = workflow["jobs"]["verify-ci"]["steps"][0]["with"]["script"]
    script = script.replace("${{ inputs.candidate_sha }}", requested)
    payload = {} if workflow_head is None else {"workflow_run": {"head_sha": workflow_head}}
    harness = """
const context = {repo: {owner: 'test', repo: 'test'}, payload: PAYLOAD};
const outputs = {};
const core = {setOutput(name, value) { outputs[name] = value; }};
const github = {rest: {git: {
  getRef: async () => ({data: {object: {sha: MAIN_SHA}}}),
}}};
(async () => { SCRIPT })()
  .then(() => { console.log(JSON.stringify(outputs)); process.exit(0); })
  .catch(() => process.exit(1));
"""
    for token, value in [
        ("PAYLOAD", json.dumps(payload)),
        ("MAIN_SHA", json.dumps(main_sha)),
        ("SCRIPT", script),
    ]:
        harness = harness.replace(token, value)

    result = subprocess.run(
        ["node", "-e", harness], capture_output=True, text=True, timeout=10
    )

    assert (result.returncode == 0) is allowed, result.stderr
    if allowed:
        assert json.loads(result.stdout)["deploy_sha"] == expected_sha


@pytest.mark.parametrize(
    "event,trigger,bypass,smoke,push_e2e,scheduled_e2e,allowed",
    [
        ("workflow_run", "E2E Tests", False, None, "success", None, True),
        ("workflow_dispatch", "", False, "success", "success", None, True),
        ("workflow_dispatch", "", False, "failure", "success", None, False),
        ("workflow_dispatch", "", False, None, "success", None, False),
        ("workflow_dispatch", "", True, "failure", "success", None, False),
        ("workflow_dispatch", "", True, "success", "success", None, True),
        ("workflow_dispatch", "", True, None, "success", None, False),
        ("workflow_run", "E2E Tests", False, None, "success", "in_progress", True),
        ("workflow_dispatch", "", False, "success", "success", "failure", True),
        ("workflow_dispatch", "", False, "success", "failure", "success", False),
        ("workflow_dispatch", "", False, "success", None, "success", False),
        ("workflow_dispatch", "", False, "success", "in_progress", "success", False),
    ],
)
def test_release_gate_requires_smoke_for_every_deployment(
    event, trigger, bypass, smoke, push_e2e, scheduled_e2e, allowed
):
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy-production.yml").read_text())
    script = workflow["jobs"]["verify-ci"]["steps"][1]["with"]["script"]
    script = script.replace("${{ github.event_name }}", event)
    script = script.replace("${{ inputs.force_after_local_preflight }}", str(bypass).lower())
    script = script.replace("${{ steps.resolve.outputs.deploy_sha }}", "candidate")
    names = [
        "Backend Tests", "Python Code Quality", "Frontend Build", "Frontend Code Quality",
        "Frontend Tests", "Coverage Report", "CI", "Wiki Check",
    ]
    runs = [
        {"name": name, "event": "push", "status": "completed", "conclusion": "success"}
        for name in names
    ]
    # GitHub returns newer scheduled runs ahead of the push run for the same SHA.
    for source, result in [("schedule", scheduled_e2e), ("push", push_e2e)]:
        if result is not None:
            pending = result == "in_progress"
            runs.append({
                "name": "E2E Tests",
                "event": source,
                "status": "in_progress" if pending else "completed",
                "conclusion": None if pending else result,
            })
    smoke_runs = [] if smoke is None else [
        {"name": "Model Smoke", "head_sha": "candidate", "status": "completed", "conclusion": smoke}
    ]
    harness = """
const context = {repo: {owner: 'test', repo: 'test'}, payload: {workflow_run: {name: TRIGGER}}};
const core = {warning() {}, info() {}};
let clock = 0;
Date.now = () => (clock += 1000000);
const github = {rest: {actions: {
  listWorkflowRunsForRepo: async () => ({data: {workflow_runs: RUNS}}),
  listWorkflowRuns: async () => ({data: {workflow_runs: SMOKE}}),
}}};
(async () => { SCRIPT })().then(() => process.exit(0)).catch(() => process.exit(1));
"""
    for token, value in [("TRIGGER", json.dumps(trigger)), ("RUNS", json.dumps(runs)),
                         ("SMOKE", json.dumps(smoke_runs)), ("SCRIPT", script)]:
        harness = harness.replace(token, value)
    result = subprocess.run(["node", "-e", harness], capture_output=True, text=True, timeout=10)
    assert (result.returncode == 0) is allowed, result.stderr


def test_backend_check_allows_full_suite_with_setup_and_report():
    workflow = _release_workflow("backend-tests.yml")
    job = workflow["jobs"]["test"]
    assert int(job["timeout-minutes"]) >= 40
    assert any("./test.sh full-backend" in step.get("run", "") for step in job["steps"])


@pytest.mark.parametrize("outcome", ["success", "failure", "unfinished"])
def test_automatic_smoke_waits_for_slow_backend_and_never_ignores_it(outcome):
    """Core E2E can finish more than 15 minutes before backend discovery."""
    workflow = _release_workflow("deploy-production.yml")
    gate = workflow["jobs"]["verify-ci"]["steps"][1]["with"]["script"]
    gate = gate.replace("${{ github.event_name }}", "workflow_run")
    gate = gate.replace("${{ steps.resolve.outputs.deploy_sha }}", "candidate")
    budget = int(_release_workflow("backend-tests.yml")["jobs"]["test"]["timeout-minutes"])
    # Execute the release step with a controlled clock and two GitHub pages
    # in time: all other checks are green, backend is still testing.
    harness = """
const context = {repo: {}, payload: {workflow_run: {name: 'E2E Tests'}}};
const core = {warning() {}, info() {}};
const names = ['Backend Tests', 'Python Code Quality', 'Frontend Build', 'Frontend Code Quality',
               'Frontend Tests', 'Coverage Report', 'CI', 'Wiki Check', 'E2E Tests'];
let clock = 0;
Date.now = () => clock;
const setTimeout = (wake, ms) => { clock += ms; wake(); };
const github = {rest: {actions: {listWorkflowRunsForRepo: async ({head_sha}) => {
  if (head_sha !== 'candidate' || clock > (BUDGET + 5) * 60000) throw Error('invalid poll');
  const runs = names.map(name => ({name, status: 'completed', event: 'push', conclusion: 'success'}));
  if (clock < (BUDGET - 10) * 60000 || OUTCOME === 'unfinished') {
    Object.assign(runs[0], {status: 'in_progress', conclusion: null});
  } else {
    runs[0].conclusion = OUTCOME;
  }
  return {data: {workflow_runs: runs}};
}}}};
(async () => { SCRIPT })().then(() => console.log('ready', clock))
                          .catch(e => console.log(e.message, clock));
"""
    harness = harness.replace("BUDGET", str(budget)).replace("OUTCOME", json.dumps(outcome))
    result = subprocess.run(
        ["node", "-e", harness.replace("SCRIPT", gate)],
        capture_output=True, text=True, check=True, timeout=10,
    ).stdout.strip()
    message, elapsed = result.rsplit(" ", 1)
    assert (budget - 10) * 60_000 <= int(elapsed) <= (budget + 5) * 60_000
    if outcome == "success":
        assert message == "ready"
    elif outcome == "failure":
        assert "Required workflow(s) failed" in message and "Backend Tests" in message
    else:
        assert "Timed out" in message and "Backend Tests" in message


def _release_workflow(name):
    # BaseLoader keeps YAML's "on" key, which safe_load interprets as True.
    return yaml.load(
        (ROOT / ".github" / "workflows" / name).read_text(),
        Loader=yaml.BaseLoader,
    )


@pytest.mark.parametrize("requested", [False, True], ids=["smoke-only", "publish"])
def test_one_explicit_path_from_model_smoke_to_production(requested):
    """Successful main smoke with deployment disabled previously still reached ECS."""
    smoke = _release_workflow("model-smoke.yml")
    production = _release_workflow("deploy-production.yml")
    trigger = production["on"]["workflow_run"]
    assert trigger["branches"] == ["main"]
    assert trigger["types"] == ["completed"]
    assert smoke["on"]["workflow_dispatch"]["inputs"]["deploy_after_success"]["default"] == "false"
    job = smoke["jobs"]["request-deploy"]
    assert job["needs"] == "model-smoke"
    assert production["jobs"]["deploy"]["needs"] == "verify-ci"
    assert "workflow_dispatch" in production["on"]
    code = """
const inputs = { deploy_after_success: REQUESTED };
const github = { event_name: 'workflow_dispatch', event: {} };
const dispatch = Boolean(SMOKE_IF);
github.event_name = 'workflow_run';
github.event = {workflow_run: {name: "Model Smoke", event: "workflow_dispatch", conclusion: "success"}};
const listener = LISTENS && Boolean(VERIFY_IF) && Boolean(DEPLOY_IF);
github.event_name = 'workflow_dispatch';
github.event = {};
const explicit = dispatch && Boolean(VERIFY_IF) && Boolean(DEPLOY_IF);
console.log(JSON.stringify({listener, explicit}));
"""
    jobs = production["jobs"]
    for token, value in (
        ("REQUESTED", json.dumps(requested)),
        ("LISTENS", json.dumps(smoke["name"] in trigger["workflows"])),
        ("SMOKE_IF", job["if"]),
        ("VERIFY_IF", jobs["verify-ci"]["if"]),
        ("DEPLOY_IF", jobs["deploy"]["if"]),
    ):
        code = code.replace(token, value)
    output = subprocess.run(
        ["node", "-e", code], capture_output=True, text=True, check=True, timeout=10
    )
    assert json.loads(output.stdout) == {"listener": False, "explicit": requested}
    assert trigger["workflows"] == ["E2E Tests"]
    assert jobs["deploy"]["if"] == "github.event_name == 'workflow_dispatch'"


@pytest.mark.parametrize(
    "source,conclusion,expect_smoke",
    [
        ("push", "success", True),
        ("push", "failure", False),
        ("push", "cancelled", False),
        ("schedule", "success", False),
        ("pull_request", "success", False),
        ("workflow_dispatch", "success", False),
    ],
)
def test_main_e2e_can_only_prepare_protected_smoke(source, conclusion, expect_smoke):
    jobs = _release_workflow("deploy-production.yml")["jobs"]
    assert jobs["request-smoke"]["needs"] == "verify-ci"
    script = jobs["request-smoke"]["steps"][0]["with"]["script"]
    assert "workflow_id: 'model-smoke.yml'" in script
    assert "deploy_after_success: 'true'" in script
    event = {"name": "E2E Tests", "event": source, "conclusion": conclusion}
    code = f"""
const github = {{ event_name: "workflow_run", event: {{ workflow_run: {json.dumps(event)} }} }};
const verify = Boolean({jobs['verify-ci']['if']});
const prepare = verify && Boolean({jobs['request-smoke']['if']});
const deploy = verify && Boolean({jobs['deploy']['if']});
console.log(JSON.stringify({{prepare, deploy}}));
"""
    output = subprocess.run(
        ["node", "-e", code], capture_output=True, text=True, check=True, timeout=10
    )
    assert json.loads(output.stdout) == {"prepare": expect_smoke, "deploy": False}
