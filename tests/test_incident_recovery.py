import sqlite3

from gatekeeper.authorization import reserve_execution
from tests.test_analysis_api import client, settings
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
