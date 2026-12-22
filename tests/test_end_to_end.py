import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.auth import token_hash
from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.github_client import DispatchUnknown, GitHubUnavailable
from gatekeeper.storage import DecisionConflict
from tests.test_analysis_api import FakeGitHub
from tests.test_auth_storage import settings
from tests.test_approval_api import decision_body
from tests.test_execution import baseline_body

BASELINE = "a" * 40
TARGET = "b" * 40


class ControlledGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.calls = 0
        self.fail_on = set()
        self.change_on = set()

    def observe(self, sha, required):
        self.calls += 1
        if self.calls in self.fail_on:
            raise GitHubUnavailable("CI unavailable")
        snapshot = super().observe(sha, required)
        if self.calls in self.change_on:
            return replace(snapshot, observations=(replace(snapshot.observations[0], attempt=99),))
        return snapshot


class WorkflowGitHub(ControlledGitHub):
    def __init__(self):
        super().__init__()
        self.dispatches = 0
        self.polls = 0
        self.outcome = "success"
        # Feature 006: the run waits at the training environment until approved.
        self.approved = False
        self.reviews = []
        self.cancelled = []

    def verify_immutable_workflow_release(self, tag, workflow_sha):
        assert tag == "training-v1"
        assert workflow_sha == "c" * 40

    def verify_training_workflow(self, workflow, workflow_sha):
        assert workflow == "training-deploy.yml"
        assert workflow_sha == "c" * 40

    def dispatch(self, workflow, ref, commit_sha, operation_id):
        self.dispatches += 1
        self.operation_id = operation_id
        self.commit_sha = commit_sha
        if self.outcome == "unknown":
            raise DispatchUnknown("response lost")
        return 123

    def workflow_run(self, run_id):
        # Как реальный GitHub: сразу после dispatch run стоит в очереди, а
        # display_title ещё не вычислен из run-name и равен имени workflow.
        # Затем run ждёт у окружения training, пока gatekeeper его не одобрит;
        # outcome "no_gate" — старый workflow без окружения: job стартует сам.
        self.polls += 1
        if self.polls <= 1:
            status = "queued"
        elif self.approved or self.outcome == "no_gate":
            status = "completed"
        else:
            status = "waiting"
        if status == "queued":
            title = "Training deployment simulation"
        elif self.outcome == "wrong_title":
            title = f"Training operation 0 commit {self.commit_sha}"
        else:
            title = f"Training operation {self.operation_id} commit {self.commit_sha}"
        completed = status == "completed"
        return {
            "id": run_id, "event": "workflow_dispatch", "path": ".github/workflows/training-deploy.yml",
            "name": "Training deployment simulation",
            "head_sha": "d" * 40 if self.outcome == "wrong_sha" else "c" * 40,
            "head_branch": "training-v0" if self.outcome == "wrong_ref" else "training-v1",
            "run_attempt": 1, "display_title": title,
            "repository": {"full_name": "example/training"}, "head_repository": {"full_name": "example/training"},
            "status": status,
            "conclusion": ("failure" if self.outcome == "failed" else "success") if completed else None,
        }

    def pending_deployments(self, run_id):
        if self.approved or any(review[2] is False for review in self.reviews) or run_id in self.cancelled:
            return []
        return [{
            "environment": {"id": 7, "name": "training"},
            "current_user_can_approve": self.outcome != "cannot_approve",
        }]

    def review_pending_deployment(self, run_id, environment_id, approve, comment):
        assert (run_id, environment_id) == (123, 7)
        self.reviews.append((run_id, environment_id, approve, comment))
        if approve:
            self.approved = True

    def workflow_run_approvals(self, run_id):
        if self.outcome == "extra_approval":
            return [
                {"state": "approved", "comment": "manual", "environments": [{"name": "training"}]},
            ]
        return [
            {"state": "approved" if approve else "rejected", "comment": comment,
             "environments": [{"name": "training"}]}
            for _, _, approve, comment in self.reviews
        ]

    def cancel_workflow_run(self, run_id):
        self.cancelled.append(run_id)

    def verify_workflow_artifact(self, run_id, operation_id, commit_sha):
        assert (run_id, operation_id, commit_sha) == (123, self.operation_id, self.commit_sha)
        if self.outcome == "bad_artifact":
            raise GitHubUnavailable("artifact mismatch")


@pytest.fixture
def setup(settings):
    settings = replace(settings, promotion_min_count=2, promotion_min_period_seconds=60)
    github = ControlledGitHub()
    with TestClient(
        create_app(settings, github=github),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        login = client.post("/session", json={"name": "operator", "password": "a-test-only-password"}).json()
        headers = {"X-CSRF-Token": login["csrf_token"]}
        baseline = analyze(client, headers, BASELINE)
        assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(baseline)).status_code == 200
        yield client, settings, github, headers


@pytest.fixture
def workflow_setup(settings):
    settings = replace(
        settings, promotion_min_count=2, promotion_min_period_seconds=60,
        workflow_dispatch_enabled=True, workflow_ref="refs/tags/training-v1", workflow_sha="c" * 40,
    )
    github = WorkflowGitHub()
    with TestClient(
        create_app(settings, github=github, start_background_threads=False),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        login = client.post("/session", json={"name": "operator", "password": "a-test-only-password"}).json()
        headers = {"X-CSRF-Token": login["csrf_token"]}
        baseline = analyze(client, headers, BASELINE)
        assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(baseline)).status_code == 200
        yield client, settings, github, headers


def analyze(client, headers, sha, action="deploy"):
    response = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": sha, "environment": "training", "action": action},
    )
    assert response.status_code == 200
    return response.json()


def promote(client, settings, headers, action):
    ids = [analyze(client, headers, TARGET, action)["recommendation_id"] for _ in range(2)]
    now = datetime.now(timezone.utc)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "UPDATE capabilities SET downgraded_at = ? WHERE action = ?",
            ((now - timedelta(seconds=240)).isoformat(), action),
        )
        for recommendation_id, age in zip(ids, (180, 90)):
            db.execute(
                "UPDATE audit_events SET timestamp = ? WHERE type = 'analysis_created' AND action_id = ?",
                ((now - timedelta(seconds=age)).isoformat(), str(recommendation_id)),
            )
    response = client.post(
        f"/capabilities/{action}/promotion", headers=headers,
        json={
            "reviewed_ids": ids, "reason": "Human reviewed recommendations and safeguards",
            "confirmations": {
                "diagnoses": True, "risks": True, "approval": True, "bounds": True, "rollback": True,
            },
        },
    )
    assert response.status_code == 200, response.text


def approve(client, headers, sha=TARGET, action="deploy"):
    result = analyze(client, headers, sha, action)
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision", headers=headers,
        json={**decision_body(result), "action": action},
    )
    assert response.status_code == 200
    return response.json()["id"]


def test_local_deployment_requires_human_promotion_and_one_time_approval(setup):
    client, settings, github, headers = setup
    assert client.get("/capabilities").json()["capabilities"][0]["current_level"] == 3
    approval = approve(client, headers)
    assert client.post("/executions", headers=headers, json={"approval_id": approval}).status_code == 409
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    result = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert result.status_code == 200
    assert result.json()["state"] == "verified_success"
    assert result.json()["github_run_id"] is None
    assert client.post("/executions", headers=headers, json={"approval_id": approval}).status_code == 409
    assert client.get(f"/executions/{result.json()['id']}").json()["actual_sha"] == TARGET
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (TARGET, "healthy")


@pytest.mark.parametrize(("changed_at", "state"), [(2, "blocked"), (3, "incident")])
def test_local_deployment_detects_changed_ci(setup, changed_at, state):
    client, settings, github, headers = setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    github.calls = 0
    github.change_on = {changed_at}
    result = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert result.status_code == 200
    assert result.json()["state"] == state
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == (
            BASELINE if state == "blocked" else TARGET
        )
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == (
            4 if state == "blocked" else 3
        )


def test_unavailable_ci_after_action_is_unverifiable_and_demotes(setup):
    client, settings, github, headers = setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    github.calls = 0
    github.fail_on = {3}
    result = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert result.json()["state"] == "unverifiable"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (TARGET, "unverified")


def test_rollback_requires_separate_approval_and_demotes_rollback_and_deploy(setup):
    client, settings, github, headers = setup
    promote(client, settings, headers, "deploy")
    promote(client, settings, headers, "rollback")
    deploy = approve(client, headers)
    assert client.post("/executions", headers=headers, json={"approval_id": deploy}).json()["state"] == (
        "verified_success"
    )
    rollback = approve(client, headers, BASELINE, "rollback")
    response = client.post("/executions", headers=headers, json={"approval_id": rollback})
    assert response.json()["state"] == "verified_success"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'rollback'").fetchone()[0] == 3
        # LORM: вызванный откат понижает и деплой, результат которого отменён.
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
        assert any(
            '"reason": "undo_invoked"' in row[0] for row in db.execute(
                "SELECT evidence FROM audit_events WHERE type = 'capability_demoted'"
            )
        )


def test_audit_failure_prevents_local_action(setup):
    client, settings, github, headers = setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_reservation BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'execution_reserved' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    assert client.post("/executions", headers=headers, json={"approval_id": approval}).status_code == 503
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE
        assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


def workflow_body(approval):
    return {"approval_id": approval, "mode": "github_workflow", "workflow_ref_risk_acknowledged": True}


def run_workflow(client, headers, approval):
    """Start a workflow execution and let the tracker take one cycle if it is still running.

    WorkflowGitHub reports the run as queued on the first poll, like GitHub right
    after dispatch, so the request itself returns running (feature 004).
    """
    response = client.post("/executions", headers=headers, json=workflow_body(approval))
    if response.status_code == 200 and response.json()["state"] == "running":
        client.app.state.workflow_tracker.tick()
        return client.get(f"/executions/{response.json()['id']}")
    return response


def test_workflow_deploy_requires_explicit_risk_acknowledgement_and_is_local(workflow_setup):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    assert client.post("/executions", headers=headers, json={
        "approval_id": approval, "mode": "github_workflow",
    }).status_code == 400
    assert github.dispatches == 0
    response = run_workflow(client, headers, approval)
    assert response.status_code == 200
    assert response.json()["state"] == "verified_success"
    assert response.json()["github_run_id"] == 123
    assert github.dispatches == 1
    assert client.post("/executions", headers=headers, json=workflow_body(approval)).status_code == 409
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (TARGET, "healthy")
        assert db.execute("SELECT execution_mode FROM executions").fetchone()[0] == "local"


def test_workflow_deployment_retains_separately_approved_local_rollback(workflow_setup):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    promote(client, settings, headers, "rollback")
    deploy = approve(client, headers)
    assert run_workflow(client, headers, deploy).json()["state"] == "verified_success"
    rollback = approve(client, headers, BASELINE, "rollback")
    assert client.post("/executions", headers=headers, json=workflow_body(rollback)).status_code == 409
    assert github.dispatches == 1
    result = client.post("/executions", headers=headers, json={"approval_id": rollback})
    assert result.json()["state"] == "verified_success"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'rollback'").fetchone()[0] == 3


def test_concurrent_workflow_requests_dispatch_only_once(workflow_setup):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(
            lambda _: client.post("/executions", headers=headers, json=workflow_body(approval)), range(2)
        ))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert github.dispatches == 1


def test_workflow_dispatch_is_disabled_by_default(setup):
    client, settings, github, headers = setup
    response = client.post("/executions", headers=headers, json=workflow_body(1))
    assert response.status_code == 409
    assert response.json()["detail"] == "GitHub workflow dispatch is not enabled"


def test_workflow_dispatch_requires_baseline(settings):
    settings = replace(
        settings, workflow_dispatch_enabled=True, workflow_ref="refs/tags/training-v1", workflow_sha="c" * 40,
    )
    github = WorkflowGitHub()
    with TestClient(
        create_app(settings, github=github, start_background_threads=False),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        login = client.post("/session", json={"name": "operator", "password": "a-test-only-password"}).json()
        headers = {"X-CSRF-Token": login["csrf_token"]}
        with sqlite3.connect(settings.database) as db:
            db.execute("UPDATE capabilities SET current_level = 4 WHERE action = 'deploy'")
        approval = approve(client, headers)
        assert client.post("/executions", headers=headers, json=workflow_body(approval)).status_code == 409
        assert github.dispatches == 0


@pytest.mark.parametrize(("outcome", "state"), [
    ("unknown", "dispatch_unknown"), ("failed", "failed"), ("bad_artifact", "unverifiable"),
    ("extra_approval", "unverifiable"), ("no_gate", "incident"),
])
def test_workflow_failure_never_changes_local_state(workflow_setup, outcome, state):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    github.outcome = outcome
    response = run_workflow(client, headers, approval)
    assert response.status_code == 200
    assert response.json()["state"] == state
    assert github.dispatches == 1
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3


# Observations: 1 reserve, 2 before dispatch, 3 at the environment gate (feature 006),
# 4 after the run, 5 before the local change, 6 after it.
@pytest.mark.parametrize(("changed_at", "state"), [
    (2, "blocked"), (3, "blocked"), (4, "incident"), (5, "incident"), (6, "incident"),
])
def test_workflow_deploy_detects_ci_changes_before_and_after_local_action(workflow_setup, changed_at, state):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    github.calls = 0
    github.change_on = {changed_at}
    response = run_workflow(client, headers, approval)
    assert response.status_code == 200
    assert response.json()["state"] == state
    with sqlite3.connect(settings.database) as db:
        expected = TARGET if changed_at == 6 else BASELINE
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == expected
        level = db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0]
        assert level == (4 if state == "blocked" else 3)


def reject_audit(settings, *events):
    with sqlite3.connect(settings.database) as db:
        for event in events:
            db.execute(
                f"CREATE TRIGGER reject_{event} BEFORE INSERT ON audit_events "
                f"WHEN NEW.type = '{event}' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
            )


def execution_row(settings):
    with sqlite3.connect(settings.database) as db:
        return {
            "state": db.execute("SELECT state FROM executions").fetchone()[0],
            "outcome": db.execute("SELECT outcome FROM executions").fetchone()[0],
            "level": db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0],
            "sandbox": db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone(),
            "incidents": db.execute(
                "SELECT COUNT(*) FROM audit_events WHERE type = 'execution_incident'"
            ).fetchone()[0],
        }


@pytest.mark.parametrize(("event", "sandbox"), [
    ("dispatch_accepted", (BASELINE, "healthy")),
    ("workflow_verified", (BASELINE, "healthy")),
    ("local_sandbox_applied", (BASELINE, "healthy")),
    ("local_sandbox_verified", (TARGET, "unverified")),
])
def test_workflow_storage_failure_after_dispatch_is_incident_and_demotes(workflow_setup, event, sandbox):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    reject_audit(settings, event)
    response = run_workflow(client, headers, approval)
    assert response.status_code == 200
    assert response.json()["state"] == "incident"
    assert github.dispatches == 1
    row = execution_row(settings)
    assert row["state"] == "incident"
    assert row["level"] == 3
    assert row["sandbox"] == sandbox
    assert row["incidents"] == 1
    if event == "dispatch_accepted":
        assert "123" in row["outcome"]
    assert client.post("/executions", headers=headers, json=workflow_body(approval)).status_code == 409
    assert github.dispatches == 1


def test_workflow_run_recording_denied_after_dispatch_is_incident(workflow_setup, monkeypatch):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    storage = client.app.state.storage

    def deny(execution_id, run_id):
        raise AuthorizationDenied("Execution is not awaiting a dispatch result")

    monkeypatch.setattr(storage, "record_dispatch_run", deny)
    response = client.post("/executions", headers=headers, json=workflow_body(approval))
    assert response.status_code == 200
    assert response.json()["state"] == "incident"
    row = execution_row(settings)
    assert row["level"] == 3
    assert "123" in row["outcome"] and "not awaiting" in row["outcome"]
    assert row["sandbox"] == (BASELINE, "healthy")


def test_workflow_verification_conflict_after_local_action_is_incident(workflow_setup, monkeypatch):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    storage = client.app.state.storage

    def conflict(*args, **kwargs):
        raise DecisionConflict("Execution is not an applied local operation")

    monkeypatch.setattr(storage, "verify_local_sandbox", conflict)
    response = run_workflow(client, headers, approval)
    assert response.status_code == 200
    assert response.json()["state"] == "incident"
    row = execution_row(settings)
    assert row["level"] == 3
    assert row["sandbox"] == (TARGET, "unverified")


def test_workflow_closed_by_review_during_run_is_not_reported_as_conflict(workflow_setup):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    storage = client.app.state.storage
    session_hash = token_hash(client.cookies["gatekeeper_session"])
    github.outcome = "failed"
    poll = github.workflow_run

    def reviewed_during_run(run_id):
        if github.polls == 0:
            storage.resolve_execution(github.operation_id, "operator", session_hash, "Stopped by operator")
        return poll(run_id)

    github.workflow_run = reviewed_during_run
    response = client.post("/executions", headers=headers, json=workflow_body(approval))
    assert response.status_code == 200
    assert response.json()["state"] == "reviewed"
    row = execution_row(settings)
    assert row["level"] == 3
    assert row["incidents"] == 0
    assert row["sandbox"] == (BASELINE, "healthy")


def test_workflow_incident_recording_failure_keeps_operation_unresolved(workflow_setup):
    client, settings, github, headers = workflow_setup
    promote(client, settings, headers, "deploy")
    approval = approve(client, headers)
    reject_audit(settings, "workflow_verified", "execution_incident")
    # The request returns while the run is queued; the tracker then fails to record
    # both the verification and the incident and leaves the operation unfinished.
    response = client.post("/executions", headers=headers, json=workflow_body(approval))
    assert response.status_code == 200
    assert response.json()["state"] == "running"
    client.app.state.workflow_tracker.tick()
    row = execution_row(settings)
    assert row["state"] == "running"
    assert row["sandbox"] == (BASELINE, "healthy")
    assert client.post("/executions", headers=headers, json=workflow_body(approval)).status_code == 409
    assert github.dispatches == 1
