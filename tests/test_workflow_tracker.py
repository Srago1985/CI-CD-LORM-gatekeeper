"""Feature 004: background workflow wait (spec US1–US4)."""
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.auth import token_hash
from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubUnavailable
from gatekeeper.storage import Storage
from tests.test_auth_storage import settings  # noqa: F401 — fixture
from tests.test_end_to_end import (
    BASELINE, TARGET, WorkflowGitHub, analyze, approve, baseline_body, promote, workflow_body,
)

TIMEOUT = 1800


class QueueGitHub(WorkflowGitHub):
    """The run stays queued until `complete` is set; reads can fail on demand."""

    def __init__(self):
        super().__init__()
        self.complete = False
        self.fail_reads = 0
        self.job_running = False  # after the gate approval the job is still in progress
        self.on_artifact = None

    def workflow_run(self, run_id):
        if self.fail_reads:
            self.fail_reads -= 1
            raise GitHubUnavailable("GitHub temporarily unavailable")
        # WorkflowGitHub completes the run from the second poll on.
        self.polls = 1 if self.complete else 0
        run = super().workflow_run(run_id)
        if self.job_running and run["status"] == "completed":
            run = {**run, "status": "in_progress", "conclusion": None}
        return run

    def verify_workflow_artifact(self, run_id, operation_id, commit_sha):
        super().verify_workflow_artifact(run_id, operation_id, commit_sha)
        if self.on_artifact is not None:
            self.on_artifact()


class Clock:
    def __init__(self):
        self.offset = 0

    def __call__(self):
        return int(time.time()) + self.offset


def workflow_settings(settings):
    return replace(
        settings, promotion_min_count=2, promotion_min_period_seconds=60,
        workflow_dispatch_enabled=True, workflow_ref="refs/tags/training-v1", workflow_sha="c" * 40,
        workflow_timeout=TIMEOUT,
    )


@contextmanager
def app_client(settings, github):
    with TestClient(
        create_app(settings, github=github, start_background_threads=False),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        clock = Clock()
        client.app.state.workflow_tracker.clock = clock
        yield client, clock


def login(client):
    response = client.post("/session", json={"name": "operator", "password": "a-test-only-password"})
    return {"X-CSRF-Token": response.json()["csrf_token"]}


@pytest.fixture
def tracked(settings):  # noqa: F811
    settings = workflow_settings(settings)
    github = QueueGitHub()
    with app_client(settings, github) as (client, clock):
        headers = login(client)
        baseline = analyze(client, headers, BASELINE)
        assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(baseline)).status_code == 200
        promote(client, settings, headers, "deploy")
        yield client, settings, github, headers, clock


def start(client, headers):
    response = client.post("/executions", headers=headers, json=workflow_body(approve(client, headers)))
    assert response.status_code == 200
    return response.json()


def db_value(settings, query, *args):
    with sqlite3.connect(settings.database) as db:
        return db.execute(query, args).fetchone()


def deploy_level(settings):
    return db_value(settings, "SELECT current_level FROM capabilities WHERE action = 'deploy'")[0]


def events(settings, event_type):
    with sqlite3.connect(settings.database) as db:
        return db.execute(
            "SELECT actor, evidence, result FROM audit_events WHERE type = ? ORDER BY id", (event_type,)
        ).fetchall()


# --- Foundation (T003) ---------------------------------------------------------------------

NEW_COLUMNS = (
    "dispatched_at", "deadline_at", "launched_by", "launch_session_hash", "resume_state", "gate_approved_at",
    "confirmed_by", "confirm_session_hash",
)


def test_migration_adds_tracking_columns_to_existing_database(settings):  # noqa: F811
    storage = Storage(settings.database)
    storage.initialize(settings)
    scope = db_value(settings, "SELECT repository, environment FROM project_scope")
    with sqlite3.connect(settings.database) as db:
        for column in NEW_COLUMNS:
            db.execute(f"ALTER TABLE executions DROP COLUMN {column}")
    Storage(settings.database).initialize(settings)
    with sqlite3.connect(settings.database) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(executions)")}
    assert set(NEW_COLUMNS) <= columns
    assert db_value(settings, "SELECT repository, environment FROM project_scope") == scope


@pytest.mark.parametrize(("field", "value"), [
    ("workflow_timeout", 59), ("workflow_timeout", 21601),
    ("workflow_poll_seconds", 1), ("workflow_poll_seconds", 61),
])
def test_workflow_wait_settings_are_bounded(settings, field, value):  # noqa: F811
    with pytest.raises(ValueError, match="GK_WORKFLOW"):
        replace(settings, **{field: value})


def test_defaults_wait_thirty_minutes():
    assert Settings.__dataclass_fields__["workflow_timeout"].default == 1800
    assert Settings.__dataclass_fields__["workflow_poll_seconds"].default == 5


# --- US1: the request does not wait for the run (T007) ------------------------------------

def test_request_returns_running_while_run_is_queued(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    assert execution["state"] == "running"
    assert execution["github_run_id"] == 123
    assert execution["launched_by"] == "operator"
    assert execution["deadline_at"] - execution["dispatched_at"] == TIMEOUT
    assert "launch_session_hash" not in execution
    assert github.dispatches == 1
    row = db_value(settings, "SELECT launch_session_hash FROM executions")
    assert row[0] == token_hash(client.cookies["gatekeeper_session"])


def test_tracker_finishes_completed_run(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "running"
    github.complete = True
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "verified_success"
    assert db_value(settings, "SELECT deployed_sha, health_status FROM sandbox") == (TARGET, "healthy")
    assert [row[2] for row in events(settings, "workflow_verified")] == ["verified"]
    assert deploy_level(settings) == 4
    assert github.dispatches == 1


def test_failed_run_found_by_tracker_demotes(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    github.outcome, github.complete = "failed", True
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "failed"
    assert deploy_level(settings) == 3
    assert db_value(settings, "SELECT deployed_sha FROM sandbox")[0] == BASELINE


# --- US2: a long queue is not a failure (T012) ---------------------------------------------

def test_long_queue_within_deadline_succeeds_without_demotion(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    clock.offset = 1200  # 20 minutes in the queue: far beyond the old 120 s limit
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "running"
    github.complete = True
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "verified_success"
    assert deploy_level(settings) == 4


def test_expired_deadline_before_gate_is_blocked_without_demotion(tracked):
    # Feature 006: the gatekeeper never approved the run, so nothing ran.
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    clock.offset = TIMEOUT + 1
    client.app.state.workflow_tracker.tick()
    result = client.get(f"/executions/{execution['id']}").json()
    assert result["state"] == "blocked"
    assert "timed out" in result["outcome"]
    assert deploy_level(settings) == 4
    assert [review[2] for review in github.reviews] == [False]  # pending deployment rejected
    assert [row[2] for row in events(settings, "workflow_gate_rejected")] == ["blocked"]


def test_expired_deadline_is_unverifiable_and_demotes(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET gate_approved_at = 1")
    clock.offset = TIMEOUT + 1
    client.app.state.workflow_tracker.tick()
    result = client.get(f"/executions/{execution['id']}").json()
    assert result["state"] == "unverifiable"
    assert "timed out" in result["outcome"]
    assert deploy_level(settings) == 3
    assert [row[2] for row in events(settings, "workflow_timed_out")] == ["unverifiable"]
    assert db_value(settings, "SELECT deployed_sha FROM sandbox")[0] == BASELINE


def test_deadline_passing_during_artifact_check_is_not_success(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    github.complete = True

    def expire():
        clock.offset = TIMEOUT + 1

    github.on_artifact = expire
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "unverifiable"
    assert len(events(settings, "workflow_timed_out")) == 1
    assert db_value(settings, "SELECT deployed_sha FROM sandbox")[0] == BASELINE


def test_transient_read_failure_retries_until_deadline(tracked):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    github.fail_reads, github.complete = 1, True
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "running"
    assert deploy_level(settings) == 4
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "verified_success"


# --- US3: confirmation when the launching session is gone (T014) ---------------------------

def park(client, settings, github, headers):
    execution = start(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute("DELETE FROM sessions")
    github.complete = True
    client.app.state.workflow_tracker.tick()
    return execution["id"]


def test_lost_session_parks_execution_without_demotion(tracked):
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    assert db_value(settings, "SELECT state, resume_state FROM executions") == (
        "awaiting_confirmation", "running",
    )
    assert db_value(settings, "SELECT deployed_sha FROM sandbox")[0] == BASELINE
    assert deploy_level(settings) == 4
    assert [row[2] for row in events(settings, "execution_awaiting_confirmation")] == ["awaiting_confirmation"]
    # A parked execution is not tracked any more and does not time out.
    clock.offset = TIMEOUT + 1
    client.app.state.workflow_tracker.tick()
    assert db_value(settings, "SELECT state FROM executions")[0] == "awaiting_confirmation"
    assert execution_id


def test_operator_confirms_and_checks_are_repeated(tracked):
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    headers = login(client)
    # After a new login the page finds the parked operation through its decision.
    recommendation_id = db_value(settings, "SELECT recommendation_id FROM approvals ORDER BY id DESC")[0]
    decision = client.get(f"/recommendations/{recommendation_id}/decision").json()
    assert decision["execution_id"] == execution_id
    assert client.post(f"/executions/{execution_id}/confirm").status_code == 403
    response = client.post(f"/executions/{execution_id}/confirm", headers=headers)
    assert response.status_code == 200
    assert response.json()["state"] == "verified_success"
    assert db_value(settings, "SELECT deployed_sha, health_status FROM sandbox") == (TARGET, "healthy")
    assert [row[0] for row in events(settings, "execution_confirmed")] == ["operator"]
    assert deploy_level(settings) == 4
    assert client.post(f"/executions/{execution_id}/confirm", headers=headers).status_code == 409


def test_confirming_operator_carries_the_run_after_the_gate(tracked):
    # Feature 006: confirmation now comes while the run waits at the gate. The job
    # still runs after the approval, so later tracker steps must use the confirming
    # session, not the launching one that is gone (found by the live check T013).
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    headers = login(client)
    github.job_running = True
    response = client.post(f"/executions/{execution_id}/confirm", headers=headers)
    assert response.status_code == 200
    assert response.json()["state"] == "running"
    assert db_value(settings, "SELECT gate_approved_at IS NOT NULL FROM executions")[0] == 1
    github.job_running = False
    client.app.state.workflow_tracker.tick()
    assert client.get(f"/executions/{execution_id}").json()["state"] == "verified_success"
    assert len(events(settings, "execution_awaiting_confirmation")) == 1
    assert db_value(settings, "SELECT launched_by, confirmed_by FROM executions") == ("operator", "operator")
    assert deploy_level(settings) == 4


def test_confirmation_after_ci_change_is_blocked_at_the_gate(tracked):
    # The session was gone at the environment gate (feature 006): nothing ran yet,
    # so a CI change found on confirmation rejects the run without demotion.
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    headers = login(client)
    github.change_on = set(range(github.calls + 1, github.calls + 10))
    response = client.post(f"/executions/{execution_id}/confirm", headers=headers)
    assert response.status_code == 200
    assert response.json()["state"] == "blocked"
    assert [review[2] for review in github.reviews] == [False]
    assert deploy_level(settings) == 4
    assert db_value(settings, "SELECT deployed_sha FROM sandbox")[0] == BASELINE


def test_agent_cannot_confirm(tracked):
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    with pytest.raises(AuthorizationDenied):
        client.app.state.storage.confirm_execution(execution_id, "agent:model", "hash")
    assert db_value(settings, "SELECT state FROM executions")[0] == "awaiting_confirmation"


def test_parked_execution_blocks_new_ones_and_can_be_reviewed(tracked):
    client, settings, github, headers, clock = tracked
    execution_id = park(client, settings, github, headers)
    headers = login(client)
    assert client.post("/executions", headers=headers, json=workflow_body(approve(client, headers))).status_code == 409
    response = client.post(
        f"/executions/{execution_id}/resolve", headers=headers,
        json={"reason": "Operator stopped the parked deployment", "acknowledged": True},
    )
    assert response.json()["state"] == "reviewed"


# --- US4: restart (T018) -------------------------------------------------------------------

@pytest.fixture
def restartable(settings):  # noqa: F811
    settings = workflow_settings(settings)
    github = QueueGitHub()
    with app_client(settings, github) as (client, clock):
        headers = login(client)
        baseline = analyze(client, headers, BASELINE)
        assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(baseline)).status_code == 200
        promote(client, settings, headers, "deploy")
        execution = start(client, headers)
    return settings, github, execution["id"]


def test_tracking_resumes_after_restart(restartable):
    settings, github, execution_id = restartable
    github.complete = True
    with app_client(settings, github) as (client, clock):
        assert [row[2] for row in events(settings, "workflow_tracking_resumed")] == ["running"]
        client.app.state.workflow_tracker.tick()
    assert db_value(settings, "SELECT state FROM executions WHERE id = ?", execution_id)[0] == "verified_success"
    assert github.dispatches == 1


def test_deadline_that_passed_while_stopped_is_unverifiable(restartable):
    settings, github, execution_id = restartable
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET deadline_at = ?, gate_approved_at = 1", (int(time.time()) - 1,))
    with app_client(settings, github) as (client, clock):
        client.app.state.workflow_tracker.tick()
    assert db_value(settings, "SELECT state FROM executions")[0] == "unverifiable"
    assert deploy_level(settings) == 3


def test_dispatch_without_run_becomes_unknown_after_restart(restartable):
    settings, github, execution_id = restartable
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET state = 'dispatching', github_run_id = NULL")
    with app_client(settings, github):
        pass
    assert db_value(settings, "SELECT state FROM executions")[0] == "dispatch_unknown"
    assert deploy_level(settings) == 3
    assert github.dispatches == 1


def test_execution_from_before_migration_gets_a_deadline(restartable):
    settings, github, execution_id = restartable
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET deadline_at = NULL, dispatched_at = NULL")
    with app_client(settings, github):
        pass
    deadline, = db_value(settings, "SELECT deadline_at FROM executions")
    assert deadline is not None and deadline > int(time.time())


# --- Concurrency (FR-009, research R8) -----------------------------------------------------

def test_lost_race_between_workers_is_not_an_incident(tracked, monkeypatch):
    client, settings, github, headers, clock = tracked
    execution = start(client, headers)
    github.complete = True
    storage = client.app.state.storage
    tracker = client.app.state.workflow_tracker
    real_mark = storage.mark_workflow_verified
    raced = []

    def mark_after_rival(*args, **kwargs):
        if not raced:
            raced.append(True)
            real_mark(*args, **kwargs)  # the rival worker wins this step: running -> verifying
        return real_mark(*args, **kwargs)  # ours is refused: the execution is no longer running

    monkeypatch.setattr(storage, "mark_workflow_verified", mark_after_rival)
    tracker.tick()
    assert events(settings, "execution_incident") == []
    assert db_value(settings, "SELECT state FROM executions")[0] == "verifying"
    tracker.tick()  # the next cycle continues from the rival's step
    assert client.get(f"/executions/{execution['id']}").json()["state"] == "verified_success"
    assert deploy_level(settings) == 4
