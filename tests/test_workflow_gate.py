"""Feature 006: the run waits at the training environment until the gatekeeper approves it."""
import sqlite3

import pytest

from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.github_client import GitHubUnavailable
from gatekeeper.storage import DecisionConflict
from tests.test_auth_storage import settings  # noqa: F401 — fixture
from tests.test_end_to_end import (  # noqa: F401 — fixture
    BASELINE, TARGET, approve, promote, workflow_body, workflow_setup,
)


def start(client, headers):
    promote(client, client.app.state.settings, headers, "deploy")
    response = client.post("/executions", headers=headers, json=workflow_body(approve(client, headers)))
    assert response.status_code == 200
    assert response.json()["state"] == "running"  # the run is queued right after dispatch
    return response.json()["id"]


def tick(client, execution_id):
    client.app.state.workflow_tracker.tick()
    return client.get(f"/executions/{execution_id}").json()


def row(settings):
    with sqlite3.connect(settings.database) as db:
        return {
            "level": db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0],
            "sandbox": db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0],
            "gate": db.execute("SELECT gate_approved_at FROM executions").fetchone()[0],
            "events": [r[0] for r in db.execute("SELECT type FROM audit_events ORDER BY id")],
        }


def test_gatekeeper_records_then_approves_its_own_run(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    assert github.reviews == []
    review = github.review_pending_deployment

    def recorded_first(run_id, environment_id, approve_it, comment):
        assert row(settings)["gate"] is not None  # the decision is in SQLite before GitHub hears it
        review(run_id, environment_id, approve_it, comment)

    github.review_pending_deployment = recorded_first
    result = tick(client, execution_id)
    assert result["state"] == "verified_success"
    assert github.reviews == [(123, 7, True, f"gatekeeper operation {execution_id}")]
    state = row(settings)
    assert state["level"] == 4 and state["sandbox"] == TARGET
    assert state["events"].index("workflow_gate_approved") < state["events"].index("workflow_verified")


def test_review_failure_is_retried_with_fresh_checks(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    review = github.review_pending_deployment
    failures = [GitHubUnavailable("GitHub did not answer")]

    def flaky(*args):
        if failures:
            raise failures.pop()
        review(*args)

    github.review_pending_deployment = flaky
    assert tick(client, execution_id)["state"] == "running"
    assert row(settings)["gate"] is not None and not github.approved
    calls = github.calls
    assert tick(client, execution_id)["state"] == "running"  # approval sent again, run not re-read yet
    assert github.approved and github.calls > calls  # CI was read again before the second approval
    assert tick(client, execution_id)["state"] == "verified_success"
    assert row(settings)["events"].count("workflow_gate_approved") == 1


def test_run_still_waiting_after_approval_is_not_rejected(workflow_setup):
    # GitHub keeps the run in `waiting` for a moment after the approval, and the
    # deployment can no longer be approved by the same user. That is our own
    # approval being processed, not a token without rights (found by live check T013).
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    run, pending = github.workflow_run, github.pending_deployments
    lag = {"polls": 2}

    def lagging_run(run_id):
        result = run(run_id)
        if github.approved and lag["polls"]:
            lag["polls"] -= 1
            return {**result, "status": "waiting", "conclusion": None}
        return result

    def lagging_pending(run_id):
        if github.approved and lag["polls"]:
            return [{"environment": {"id": 7, "name": "training"}, "current_user_can_approve": False}]
        return pending(run_id)

    github.workflow_run, github.pending_deployments = lagging_run, lagging_pending
    assert tick(client, execution_id)["state"] == "running"  # approved, GitHub still shows waiting
    assert tick(client, execution_id)["state"] == "running"
    assert tick(client, execution_id)["state"] == "verified_success"
    assert github.reviews == [(123, 7, True, f"gatekeeper operation {execution_id}")]
    assert github.cancelled == []
    assert "workflow_gate_rejected" not in row(settings)["events"]


def test_approved_gate_is_not_approved_twice(workflow_setup):
    # GitHub already has our approval but still offers the deployment for approval:
    # a second approval would break the "exactly one approval" check.
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    run, pending = github.workflow_run, github.pending_deployments
    lag = {"polls": 2}

    def lagging_run(run_id):
        result = run(run_id)
        if github.approved and lag["polls"]:
            lag["polls"] -= 1
            return {**result, "status": "waiting", "conclusion": None}
        return result

    def still_pending(run_id):
        if github.approved and lag["polls"]:
            return [{"environment": {"id": 7, "name": "training"}, "current_user_can_approve": True}]
        return pending(run_id)

    github.workflow_run, github.pending_deployments = lagging_run, still_pending
    assert tick(client, execution_id)["state"] == "running"
    assert tick(client, execution_id)["state"] == "running"
    assert tick(client, execution_id)["state"] == "verified_success"
    assert len(github.reviews) == 1


@pytest.mark.parametrize("outcome", ["wrong_sha", "wrong_ref", "wrong_title"])
def test_mismatching_run_is_rejected_without_demotion(workflow_setup, outcome):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    github.outcome = outcome
    result = tick(client, execution_id)
    assert result["state"] == "blocked"
    assert [review[2] for review in github.reviews] == [False]
    state = row(settings)
    assert state["level"] == 4 and state["sandbox"] == BASELINE and state["gate"] is None
    assert "workflow_gate_rejected" in state["events"]
    assert "execution_incident" not in state["events"]


def test_token_that_cannot_approve_cancels_the_run(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    github.outcome = "cannot_approve"
    result = tick(client, execution_id)
    assert result["state"] == "blocked"
    assert "cannot approve" in result["outcome"]
    assert github.reviews == [] and github.cancelled == [123]
    assert row(settings)["level"] == 4


def test_unexpected_environment_is_rejected(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    github.pending_deployments = lambda run_id: [
        {"environment": {"id": 8, "name": "production"}, "current_user_can_approve": True},
    ]
    github.review_pending_deployment = lambda *args: github.reviews.append(args)
    result = tick(client, execution_id)
    assert result["state"] == "blocked"
    assert [review[2] for review in github.reviews] == [False]
    assert row(settings)["level"] == 4


def test_capability_change_before_the_gate_rejects_the_run(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET version = version + 1 WHERE action = 'deploy'")
    result = tick(client, execution_id)
    assert result["state"] == "blocked"
    assert result["outcome"] == "Approval or capability is no longer valid"
    assert [review[2] for review in github.reviews] == [False]
    assert "workflow_gate_denied" in row(settings)["events"]


@pytest.mark.parametrize("pause", ["no_pending", "default_title", "ci_unavailable"])
def test_gate_waits_while_github_is_not_ready(workflow_setup, pause):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    original = github.workflow_run
    if pause == "no_pending":
        github.pending_deployments = lambda run_id: []
    elif pause == "default_title":
        def default_title(run_id):
            run = original(run_id)
            return {**run, "display_title": run["name"]}
        github.workflow_run = default_title
    else:
        github.fail_on = set(range(github.calls + 1, github.calls + 5))
    result = tick(client, execution_id)
    assert result["state"] == "running"
    assert github.reviews == [] and github.cancelled == []
    assert row(settings)["gate"] is None and row(settings)["level"] == 4


def test_run_started_without_gate_approval_demotes(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    github.outcome = "no_gate"
    result = tick(client, execution_id)
    assert result["state"] == "incident"
    assert result["outcome"] == "Workflow run started without gatekeeper approval"
    assert row(settings)["level"] == 3 and row(settings)["sandbox"] == BASELINE


def test_agent_cannot_approve_the_gate(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    storage = client.app.state.storage
    snapshot = github.observe(TARGET, settings.required_checks)
    with pytest.raises(AuthorizationDenied):
        storage.approve_workflow_gate(execution_id, "agent:model", "hash", snapshot)
    assert row(settings)["gate"] is None


def test_gate_rejection_needs_a_running_execution(workflow_setup):
    client, settings, github, headers = workflow_setup
    execution_id = start(client, headers)
    storage = client.app.state.storage
    storage.reject_workflow_gate(execution_id, "Rejected in test")
    with pytest.raises(DecisionConflict):
        storage.reject_workflow_gate(execution_id, "Rejected twice")


def test_trusted_workflow_waits_for_the_training_environment():
    import re
    from pathlib import Path

    text = (Path(__file__).parents[1] / ".github/workflows/training-deploy.yml").read_text(encoding="utf-8")
    jobs = text.split("\njobs:\n", 1)[1]
    assert re.findall(r"^  ([A-Za-z0-9_-]+):$", jobs, re.M) == ["simulate"]  # nothing runs before the gate
    assert re.search(r"^    environment: training$", jobs, re.M)
