import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.github_client import DispatchUnknown, Observation, Snapshot
from tests.test_analysis_api import settings
from tests.test_approval_api import analysis, decision_body

pytestmark = pytest.mark.skip(reason="L4 executor remains disabled until its workflow ref is secured")

SHA = "a" * 40
WORKFLOW_SHA = "b" * 40
BASELINE = "c" * 40


class TrainingGitHub:
    def __init__(self):
        self.observations = 0
        self.dispatches = 0
        self.changed_on = set()
        self.unknown_dispatch = False
        self.conclusion = "success"

    def observe(self, sha, required):
        self.observations += 1
        changed = self.observations in self.changed_on
        return Snapshot(
            "example/training", sha, "training", required,
            (Observation("tests", "check_run", 1, "completed", "success",
                         run_id=4, attempt=2 if changed else 1, suite_id=2,
                         check_id=5 if changed else 3),),
            "2026-01-01T10:00:00Z",
        )

    def verify_training_workflow(self, workflow, workflow_sha):
        assert workflow == "training-deploy.yml"
        assert workflow_sha == WORKFLOW_SHA

    def dispatch(self, workflow, ref, sha, operation_id):
        self.dispatches += 1
        if self.unknown_dispatch:
            raise DispatchUnknown("unknown")
        self.operation_id = operation_id
        self.sha = sha
        return 42

    def workflow_run(self, run_id):
        return {
            "id": run_id, "status": "completed", "conclusion": self.conclusion,
            "event": "workflow_dispatch", "head_sha": WORKFLOW_SHA,
            "path": ".github/workflows/training-deploy.yml", "run_attempt": 1,
            "display_title": f"Training operation {self.operation_id} commit {self.sha}",
        }


@pytest.fixture
def setup(settings):
    settings = replace(settings, workflow_ref="training-tag", workflow_sha=WORKFLOW_SHA)
    github = TrainingGitHub()
    with TestClient(
        create_app(settings, github=github),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        with sqlite3.connect(settings.database) as db:
            db.execute("UPDATE capabilities SET current_level = 4, version = 2 WHERE action = 'deploy'")
            db.execute("UPDATE sandbox SET deployed_sha = ?, health_status = 'healthy'", (BASELINE,))
        login = client.post(
            "/session", json={"name": "operator", "password": "a-test-only-password"}
        ).json()
        headers = {"X-CSRF-Token": login["csrf_token"]}
        yield client, settings, github, headers


def create_approval(client, headers):
    result = analysis(client, headers)
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision",
        headers=headers, json=decision_body(result),
    )
    assert response.status_code == 200
    return response.json()["id"]


def test_success_executes_once_and_verifies_sandbox_and_ci(setup):
    client, settings, github, headers = setup
    approval = create_approval(client, headers)
    response = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert response.status_code == 200
    assert response.json()["state"] == "verified_success"
    assert github.dispatches == 1
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (SHA, "healthy")
        assert db.execute("SELECT state, github_run_id FROM executions").fetchone() == ("verified_success", 42)
    assert client.post("/executions", headers=headers, json={"approval_id": approval}).status_code == 409
    assert github.dispatches == 1


def test_failed_workflow_demotes_to_l3(setup):
    client, settings, github, headers = setup
    github.conclusion = "failure"
    approval = create_approval(client, headers)
    response = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert response.json()["state"] == "failed"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE


@pytest.mark.parametrize(("changed_on", "state"), [({3}, "blocked"), ({4}, "incident")])
def test_ci_change_before_or_after_action_is_never_success(setup, changed_on, state):
    client, settings, github, headers = setup
    github.changed_on = changed_on
    approval = create_approval(client, headers)
    response = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert response.json()["state"] == state
    with sqlite3.connect(settings.database) as db:
        deployed = db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0]
        assert deployed == (BASELINE if state == "blocked" else SHA)
        if state == "incident":
            assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3


def test_dispatch_unknown_is_not_retried_and_demotes(setup):
    client, settings, github, headers = setup
    github.unknown_dispatch = True
    approval = create_approval(client, headers)
    response = client.post("/executions", headers=headers, json={"approval_id": approval})
    assert response.json()["state"] == "dispatch_unknown"
    assert github.dispatches == 1
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == BASELINE


def test_unavailable_audit_prevents_dispatch(setup):
    client, settings, github, headers = setup
    approval = create_approval(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_reservation BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'execution_reserved' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    assert client.post("/executions", headers=headers, json={"approval_id": approval}).status_code == 503
    assert github.dispatches == 0
