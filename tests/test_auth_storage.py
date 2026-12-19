import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.config import Settings
from gatekeeper.storage import Storage


@pytest.fixture
def settings(tmp_path):
    return Settings(
        database=tmp_path / "test.sqlite3",
        repository="example/training",
        environment="training",
        required_checks=({"name": "tests", "kind": "check_run", "source_id": 1},),
        github_token="test-token",
        operator_name="operator",
        operator_password="a-test-only-password",
    )


@pytest.fixture
def client(settings):
    app = create_app(settings)
    with TestClient(
        app, base_url="http://localhost", client=("127.0.0.1", 50000)
    ) as test_client:
        yield test_client


def login(client):
    return client.post(
        "/session", json={"name": "operator", "password": "a-test-only-password"}
    )


def test_unknown_inactive_and_wrong_password_rejected(client, settings):
    assert client.post("/session", json={"name": "nobody", "password": "x"}).status_code == 401
    assert client.post("/session", json={"name": "operator", "password": "wrong"}).status_code == 401
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE operators SET active = 0")
    assert login(client).status_code == 401


def test_invalid_session_and_csrf_rejected(client):
    assert client.get("/session").status_code == 401
    response = login(client)
    assert response.status_code == 200
    csrf = response.json()["csrf_token"]
    assert client.get("/session").json()["name"] == "operator"
    assert client.post("/session/logout").status_code == 403
    assert client.post("/session/logout", headers={"X-CSRF-Token": "bad"}).status_code == 403
    assert client.post("/session/logout", headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/session").status_code == 401


def test_deactivated_operator_loses_existing_session(client, settings):
    assert login(client).status_code == 200
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE operators SET active = 0")
    assert client.get("/session").status_code == 401


def test_rejects_non_local_requests_and_cross_origin_login(client):
    response = client.post(
        "/session",
        json={"name": "operator", "password": "a-test-only-password"},
        headers={"Origin": "https://attacker.example"},
    )
    assert response.status_code == 403
    assert client.get("/session", headers={"Host": "attacker.example"}).status_code == 400
    with TestClient(
        create_app(client.app.state.settings),
        base_url="http://localhost",
        client=("192.0.2.1", 50000),
    ) as remote:
        assert remote.get("/session").status_code == 403


def test_session_and_audit_are_atomic(settings):
    storage = Storage(settings.database)
    storage.initialize(settings)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        storage.create_session("operator", "session-hash", "csrf-hash", 9999999999)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0


def test_context_and_audit_are_atomic(settings):
    storage = Storage(settings.database)
    storage.initialize(settings)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.record_context("example/training", "a" * 40, "training", "operator")
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM release_contexts").fetchone()[0] == 0


def test_sandbox_update_requires_current_revision_and_audit(settings):
    storage = Storage(settings.database)
    storage.initialize(settings)
    assert storage.update_sandbox("training", "a" * 40, "healthy", 0, "operator") == 1
    with pytest.raises(ValueError, match="revision"):
        storage.update_sandbox("training", "b" * 40, "healthy", 0, "operator")
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.update_sandbox("training", "b" * 40, "healthy", 1, "operator")
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT deployed_sha, health_status, revision FROM sandbox"
        ).fetchone() == ("a" * 40, "healthy", 1)


def test_storage_failure_is_not_reported_as_success(client, settings):
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_audit BEFORE INSERT ON audit_events "
            "BEGIN SELECT RAISE(ABORT, 'audit unavailable'); END"
        )
    assert login(client).status_code == 503
    assert client.get("/session").status_code == 401


def test_configuration_rejects_missing_or_ambiguous_checks(monkeypatch, tmp_path):
    monkeypatch.setenv("GK_DATABASE", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("GK_REPOSITORY", "example/training")
    monkeypatch.setenv("GK_ENVIRONMENT", "training")
    monkeypatch.setenv("GK_GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("GK_OPERATOR", "operator")
    monkeypatch.setenv("GK_OPERATOR_PASSWORD", "a-test-only-password")
    monkeypatch.delenv("GK_REQUIRED_CHECKS", raising=False)
    with pytest.raises(ValueError, match="GK_REQUIRED_CHECKS"):
        Settings.from_env()
    monkeypatch.setenv("GK_REQUIRED_CHECKS", '[{"name":"tests","kind":"check_run"}]')
    with pytest.raises(ValueError, match="source_id"):
        Settings.from_env()
    monkeypatch.setenv("GK_REQUIRED_CHECKS", '[{"name":"tests","kind":"check_run","source_id":1}]')
    monkeypatch.setenv("GK_LLM_TIMEOUT", "180")
    assert Settings.from_env().llm_timeout == 180


@pytest.mark.parametrize(
    ("check", "message"),
    [
        ({"name": "ci", "kind": "status", "source_id": 41898282}, "requires workflow_id"),
        ({"name": "ci", "kind": "check_run", "source_id": 1, "workflow_id": 5}, "only for status"),
        ({"name": "ci", "kind": "status", "source_id": 13, "workflow_id": 0}, "workflow_id"),
        ({"name": "ci", "kind": "status", "source_id": 13, "workflow_id": "5"}, "workflow_id"),
        ({"name": "ci", "kind": "status", "source_id": 13, "extra": 1}, "must contain"),
    ],
)
def test_configuration_validates_status_workflow_binding(settings, check, message):
    with pytest.raises(ValueError, match=message):
        replace(settings, required_checks=(check,))


def test_configuration_accepts_bound_and_external_statuses(settings):
    replace(settings, required_checks=(
        {"name": "ci", "kind": "status", "source_id": 41898282, "workflow_id": 5},
        {"name": "jenkins", "kind": "status", "source_id": 13},
    ))


@pytest.mark.parametrize("timeout", [0, -1, 601, float("nan")])
def test_configuration_rejects_invalid_llm_timeout(settings, timeout):
    with pytest.raises(ValueError, match="GK_LLM_TIMEOUT"):
        replace(settings, llm_timeout=timeout)


def test_workflow_dispatch_requires_explicit_qualified_tag_and_sha(settings):
    with pytest.raises(ValueError, match="qualified tag"):
        replace(settings, workflow_dispatch_enabled=True)
    with pytest.raises(ValueError, match="qualified tag"):
        replace(settings, workflow_dispatch_enabled=True, workflow_ref="branch", workflow_sha="a" * 40)
    configured = replace(
        settings, workflow_dispatch_enabled=True, workflow_ref="refs/tags/training-v1", workflow_sha="a" * 40,
    )
    assert configured.workflow_dispatch_enabled


@pytest.mark.parametrize("ref", ["refs/tags/", "refs/tags/training.lock", "refs/tags/training."])
def test_workflow_dispatch_rejects_invalid_release_tags(settings, ref):
    with pytest.raises(ValueError, match="qualified tag"):
        replace(settings, workflow_dispatch_enabled=True, workflow_ref=ref, workflow_sha="a" * 40)
