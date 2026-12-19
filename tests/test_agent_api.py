import pytest

from tests.agent_helpers import agent_client, agent_settings, fake_github, fake_model, login, settings  # noqa: F401

MUTATING = [
    ("/agent/pause", {"acknowledged": True}),
    ("/agent/resume", {"acknowledged": True}),
    ("/agent/tasks", {"goal": "promotion_dossier", "capability": "deploy"}),
    ("/agent/artifacts/1/feedback", {"feedback": "wrong", "acknowledged": True}),
    ("/agent/capabilities/diagnose/promotion", {"reason": "r", "acknowledged": True}),
]


@pytest.mark.parametrize("path", ["/agent", "/agent/tasks", "/agent/tasks/1"])
def test_agent_reads_require_session(agent_client, path):
    assert agent_client.get(path).status_code == 401


@pytest.mark.parametrize("path,body", MUTATING)
def test_agent_writes_require_session_and_csrf(agent_client, path, body):
    assert agent_client.post(path, json=body).status_code == 401
    login(agent_client)
    assert agent_client.post(path, json=body).status_code == 403


def test_agent_view_is_spa_shell(agent_client):
    response = agent_client.get("/agent/view")
    assert response.status_code == 200 and "/assets/" in response.text


def test_agent_state_and_capabilities_are_exposed(agent_client):
    headers = login(agent_client)
    state = agent_client.get("/agent", headers=headers).json()
    assert state["enabled"] is True and state["paused"] is False and state["model"] == "fake-model"
    caps = agent_client.get("/capabilities", headers=headers).json()
    assert {item["name"] for item in caps["agent_capabilities"]} == {"observe", "diagnose", "propose"}


def test_agent_promotion_never_exceeds_registered_level(agent_client):
    headers = login(agent_client)
    response = agent_client.post("/agent/capabilities/propose/promotion", headers=headers,
                                 json={"reason": "r", "acknowledged": True})
    assert response.status_code == 409


def test_unknown_task_and_artifact_return_404(agent_client):
    headers = login(agent_client)
    assert agent_client.get("/agent/tasks/999", headers=headers).status_code == 404
    assert agent_client.post("/agent/artifacts/999/feedback", headers=headers,
                             json={"feedback": "wrong", "acknowledged": True}).status_code == 404
    assert agent_client.post("/agent/tasks", headers=headers,
                             json={"goal": "diagnose", "recommendation_id": 999}).status_code == 404
