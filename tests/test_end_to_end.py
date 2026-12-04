import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.github_client import GitHubUnavailable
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


def test_rollback_requires_separate_approval_and_demotes_rollback(setup):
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
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 4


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
