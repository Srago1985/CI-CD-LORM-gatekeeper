import sqlite3

from tests.test_analysis_api import SHA, client, login, settings


def analysis(client, headers):
    response = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
    )
    return response.json()


def decision_body(result):
    return {
        "decision": "approved",
        "action": "deploy",
        "commit_sha": result["snapshot"]["commit_sha"],
        "environment": result["snapshot"]["environment"],
        "snapshot_fingerprint": result["snapshot"]["fingerprint"],
        "acknowledged": True,
    }


def test_decision_requires_session_csrf_and_exact_context(client):
    headers = login(client)
    result = analysis(client, headers)
    url = f"/recommendations/{result['recommendation_id']}/decision"
    body = decision_body(result)
    assert client.post(url, json=body).status_code == 403
    for field, value in (
        ("commit_sha", "b" * 40),
        ("environment", "other"),
        ("action", "rollback"),
        ("snapshot_fingerprint", "c" * 64),
    ):
        assert client.post(url, headers=headers, json={**body, field: value}).status_code == 409
    assert client.post(url, headers=headers, json={**body, "acknowledged": False}).status_code == 422


def test_decision_is_recorded_once_and_execution_is_blocked_at_l3(client):
    headers = login(client)
    result = analysis(client, headers)
    url = f"/recommendations/{result['recommendation_id']}/decision"
    body = decision_body(result)
    read = client.get(f"/recommendations/{result['recommendation_id']}")
    assert read.status_code == 200
    assert read.json()["recommendation"]["subject_action"] == "deploy"
    approved = client.post(url, headers=headers, json=body)
    assert approved.status_code == 200
    assert approved.json()["decision"] == "approved"
    stored = client.get(url)
    assert stored.status_code == 200
    assert stored.json()["id"] == approved.json()["id"]
    assert stored.json()["consumed"] == 0
    assert client.post(url, headers=headers, json=body).status_code == 409
    execution = client.post("/executions", headers=headers, json={"approval_id": approved.json()["id"]})
    assert execution.status_code == 409


def test_delay_cannot_be_approved_for_deployment(client):
    from tests.test_analysis_api import FakeGitHub

    client.app.state.github = FakeGitHub(fail=True)
    headers = login(client)
    result = analysis(client, headers)
    url = f"/recommendations/{result['recommendation_id']}/decision"
    body = decision_body(result)
    assert client.post(url, headers=headers, json=body).status_code == 409
    rejected = client.post(url, headers=headers, json={**body, "decision": "rejected"})
    assert rejected.status_code == 200
    assert rejected.json()["decision"] == "rejected"


def test_decision_rolls_back_if_audit_unavailable(client, settings):
    headers = login(client)
    result = analysis(client, headers)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_decision BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'decision_recorded' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision",
        headers=headers, json=decision_body(result),
    )
    assert response.status_code == 503
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0


def test_rollback_requires_its_own_recommendation_and_approval(client, settings):
    headers = login(client)
    deploy = analysis(client, headers)
    response = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": SHA, "environment": "training", "action": "rollback"},
    )
    assert response.status_code == 200
    rollback = response.json()
    assert rollback["recommendation"]["action"] == "rollback"
    assert rollback["recommendation"]["subject_action"] == "rollback"
    url = f"/recommendations/{rollback['recommendation_id']}/decision"
    assert client.post(url, headers=headers, json=decision_body(rollback)).status_code == 409
    approval = client.post(url, headers=headers, json={**decision_body(rollback), "action": "rollback"})
    assert approval.status_code == 200
    assert approval.json()["action"] == "rollback"
    assert client.post("/executions", headers=headers, json={"approval_id": approval.json()["id"]}).status_code == 409
    assert deploy["recommendation_id"] != rollback["recommendation_id"]
    read = client.get(f"/recommendations/{rollback['recommendation_id']}")
    assert read.status_code == 200
    assert read.json()["recommendation"]["action"] == "rollback"


def test_unavailable_rollback_cannot_be_approved(client):
    from tests.test_analysis_api import FakeGitHub

    client.app.state.github = FakeGitHub(fail=True)
    headers = login(client)
    response = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": SHA, "environment": "training", "action": "rollback"},
    )
    result = response.json()
    assert result["recommendation"]["action"] == "delay"
    assert result["recommendation"]["subject_action"] == "rollback"
    url = f"/recommendations/{result['recommendation_id']}/decision"
    body = {**decision_body(result), "action": "rollback"}
    assert client.post(url, headers=headers, json=body).status_code == 409
    assert client.post(url, headers=headers, json={**body, "decision": "rejected"}).status_code == 200
