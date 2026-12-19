from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from tests.fakes import FakeAgentGitHub, FakeModel
from tests.test_auth_storage import settings  # noqa: F401 — fixture re-export


@pytest.fixture
def agent_settings(settings):  # noqa: F811
    return replace(settings, agent_enabled=True, llm_model="fake-model")


@pytest.fixture
def fake_github():
    return FakeAgentGitHub()


@pytest.fixture
def fake_model():
    return FakeModel()


@pytest.fixture
def agent_client(agent_settings, fake_github, fake_model):
    app = create_app(agent_settings, github=fake_github, agent_model=fake_model, start_agent_thread=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        yield client


def login(client):
    response = client.post("/session", json={"name": "operator", "password": "a-test-only-password"})
    return {"X-CSRF-Token": response.json()["csrf_token"]}


def tick(client):
    client.app.state.agent_watcher.tick()
