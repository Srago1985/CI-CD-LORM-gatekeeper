import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.github_client import GitHubUnavailable, Observation, Snapshot
from tests.test_auth_storage import settings

SHA = "a" * 40


class FakeGitHub:
    def __init__(self, fail=False):
        self.fail = fail

    def observe(self, sha, required):
        if self.fail:
            raise GitHubUnavailable("GitHub data unavailable")
        return Snapshot(
            "example/training", sha, "training", required,
            (Observation("tests", "check_run", 1, "completed", "success",
                         run_id=4, attempt=1, suite_id=2, check_id=3),),
            "2026-01-01T10:00:00Z",
        )


@pytest.fixture
def client(settings):
    with TestClient(
        create_app(settings, github=FakeGitHub()),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as instance:
        yield instance


def login(client):
    response = client.post(
        "/session", json={"name": "operator", "password": "a-test-only-password"}
    )
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def test_analysis_requires_auth_csrf_and_matching_environment(client):
    body = {"commit_sha": SHA, "environment": "training"}
    assert client.post("/analyses", json=body).status_code == 401
    headers = login(client)
    assert client.post("/analyses", json=body).status_code == 403
    assert client.post(
        "/analyses", headers=headers, json={**body, "environment": "other"}
    ).status_code == 400
    assert client.post(
        "/analyses", headers=headers, json={**body, "commit_sha": "abc"}
    ).status_code == 422


def test_spa_shell_is_served_without_session_and_data_stays_protected(client):
    for path in ("/", "/recommendations/1/view", "/capabilities/view", "/audit/view", "/unknown/spa/route"):
        response = client.get(path)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "/assets/" in response.text
    assert client.get("/recommendations/1").status_code == 401
    assert client.get("/capabilities").status_code == 401
    assert client.get("/audit").status_code == 401


def test_ui_context_exposes_only_public_configuration(client, settings):
    body = client.get("/ui-context").json()
    assert body == {
        "repository": settings.repository,
        "environment": settings.environment,
        "workflow_dispatch_enabled": settings.workflow_dispatch_enabled,
        "demo": False,
    }
    assert "token" not in str(body).lower()


def test_analysis_and_recommendation_are_persisted_with_evidence(client, settings):
    headers = login(client)
    response = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["recommendation"]["action"] == "deploy"
    assert body["snapshot"]["commit_sha"] == SHA
    assert body["snapshot"]["observations"][0]["attempt"] == 1
    read = client.get(f"/recommendations/{body['recommendation_id']}")
    assert read.status_code == 200
    assert read.json() == body
    view = client.get(f"/recommendations/{body['recommendation_id']}/view")
    assert view.status_code == 200
    assert read.json()["snapshot"]["commit_sha"] == SHA
    assert read.json()["snapshot"]["fingerprint"] == body["snapshot"]["fingerprint"]
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM observation_snapshots").fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'analysis_created'"
        ).fetchone()[0] == 1


def test_unavailable_github_is_persisted_as_uncertain_delay(client):
    client.app.state.github = FakeGitHub(fail=True)
    headers = login(client)
    response = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
    )
    assert response.status_code == 200
    assert response.json()["recommendation"]["action"] == "delay"
    assert response.json()["snapshot"]["observations"][0]["status"] == "unknown"


def test_requested_unconfigured_model_is_reported_without_claiming_llm_output(client):
    headers = login(client)
    response = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": SHA, "environment": "training", "explanation_mode": "local_llm"},
    )
    assert response.status_code == 200
    recommendation = response.json()["recommendation"]
    assert recommendation["mode"] == "deterministic"
    assert recommendation["llm_status"] == "not_configured"
    assert recommendation["llm_explanation"] is None


def test_configured_model_uses_timeout_and_returns_explanation(settings, monkeypatch):
    seen = {}

    class Model:
        def __init__(self, model, *, port, timeout):
            seen.update(model=model, port=port, timeout=timeout)

        def explain(self, recommendation):
            return "CI facts explained"

        def close(self):
            pass

    monkeypatch.setattr("gatekeeper.app.LocalExplainer", Model)
    configured = replace(settings, llm_model="phi3:latest", llm_timeout=180)
    with TestClient(
        create_app(configured, github=FakeGitHub()),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as instance:
        headers = login(instance)
        response = instance.post(
            "/analyses", headers=headers,
            json={"commit_sha": SHA, "environment": "training", "explanation_mode": "local_llm"},
        )
    assert seen == {"model": "phi3:latest", "port": 11434, "timeout": 180}
    assert response.json()["recommendation"]["llm_status"] == "available"
    assert response.json()["recommendation"]["llm_explanation"] == "CI facts explained"


def test_analysis_rolls_back_if_audit_unavailable(client, settings):
    headers = login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_analysis BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'analysis_created' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    assert client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
    ).status_code == 503
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM observation_snapshots").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0] == 0
