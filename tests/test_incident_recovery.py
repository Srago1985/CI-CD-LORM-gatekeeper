import sqlite3

from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.authorization import reserve_execution
from tests.test_analysis_api import FakeGitHub, client, settings
from tests.test_authorization import approved_operation


def test_unfinished_operation_requires_human_review_without_retry(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    execution_id = reserve_execution(
        client.app.state.storage, approval_id, "operator", session_hash, snapshot
    )
    url = f"/executions/{execution_id}/resolve"
    payload = {"reason": "Reviewed after restart; no retry", "acknowledged": True}
    assert client.post(url, json=payload).status_code == 403
    login_again = client.post(
        "/session", json={"name": "operator", "password": "a-test-only-password"}
    )
    headers = {"X-CSRF-Token": login_again.json()["csrf_token"]}
    response = client.post(url, headers=headers, json=payload)
    assert response.status_code == 200
    assert response.json()["state"] == "reviewed"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT state, github_run_id FROM executions").fetchone() == ("reviewed", None)
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'deploy'"
        ).fetchone()[0] == 3
        assert db.execute("SELECT consumed FROM approvals").fetchone()[0] == 1
    assert client.post(url, headers=headers, json=payload).status_code == 409


def test_execution_status_is_visible_only_to_operator(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    execution_id = reserve_execution(
        client.app.state.storage, approval_id, "operator", session_hash, snapshot
    )
    result = client.get(f"/executions/{execution_id}")
    assert result.status_code == 200
    assert result.json()["state"] == "reserved"
    assert result.json()["commit_sha"] == snapshot.commit_sha
    assert result.json()["action"] == "deploy"
    assert client.get("/executions/999999").status_code == 404
    client.cookies.clear()
    assert client.get(f"/executions/{execution_id}").status_code == 401


def test_running_workflow_requires_review_after_restart(settings):
    with TestClient(
        create_app(settings, github=FakeGitHub()),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as first:
        approval_id, snapshot, session_hash = approved_operation(first, settings, level=4)
        storage = first.app.state.storage
        execution_id = reserve_execution(storage, approval_id, "operator", session_hash, snapshot)
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
        storage.record_dispatch_run(execution_id, 123)
    with TestClient(
        create_app(settings, github=FakeGitHub()),
        base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as restarted:
        login = restarted.post("/session", json={"name": "operator", "password": "a-test-only-password"}).json()
        headers = {"X-CSRF-Token": login["csrf_token"]}
        assert restarted.get(f"/executions/{execution_id}").json()["state"] == "running"
        result = restarted.post(
            f"/executions/{execution_id}/resolve", headers=headers,
            json={"reason": "Reviewed after restart; no retry", "acknowledged": True},
        )
        assert result.json()["state"] == "reviewed"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
