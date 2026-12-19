"""T041 (фича 003): opt-in проверка агента с настоящей локальной моделью Ollama.

Запуск вручную на машине с Ollama:

    $env:GK_LIVE_OLLAMA_TEST = 'true'
    $env:GK_LLM_MODEL = 'qwen2.5:7b'      # модель должна быть загружена: ollama pull ...
    .\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_ollama_live.py

GitHub не используется: лог и CI подставляются фальшивыми, модель — настоящая.
Проверяется весь путь: шаги модели, политика, проверка цитат, артефакт и журнал.
"""
import os
import sqlite3
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gatekeeper.agent.llm import AgentStep, OllamaAgentModel
from gatekeeper.app import create_app
from tests.fakes import RED, FakeAgentGitHub
from tests.test_auth_storage import settings  # noqa: F401 — fixture

pytestmark = pytest.mark.skipif(
    os.environ.get("GK_LIVE_OLLAMA_TEST", "").lower() != "true",
    reason="live Ollama checks are opt-in: set GK_LIVE_OLLAMA_TEST=true",
)


@pytest.fixture
def model():
    name = os.environ.get("GK_LLM_MODEL")
    if not name:
        pytest.skip("live Ollama checks require GK_LLM_MODEL")
    instance = OllamaAgentModel(
        name, port=int(os.environ.get("GK_LLM_PORT", "11434")),
        timeout=float(os.environ.get("GK_LLM_TIMEOUT", "300")),
    )
    yield instance
    instance.close()


def test_model_returns_a_valid_json_step(model):
    reply = model.step([
        {"role": "system", "content": 'Reply with exactly one JSON object: {"type": "final", "summary": "<text>"}.'},
        {"role": "user", "content": "Say that the check is finished."},
    ])
    assert isinstance(reply, AgentStep), f"model step was rejected: {reply}"


def test_real_model_diagnoses_failed_ci_through_the_full_agent_path(settings, model):  # noqa: F811
    github = FakeAgentGitHub()
    github.commits = [RED]
    agent_settings = replace(settings, agent_enabled=True, llm_model=model.name, agent_task_timeout=900)
    app = create_app(agent_settings, github=github, agent_model=model, start_agent_thread=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        client.app.state.agent_watcher.tick()
        storage = client.app.state.storage
        tasks = {task["goal"]: task for task in storage.list_agent_tasks()["tasks"]}
        assert tasks["analyze"]["state"] == "succeeded"
        diagnose = storage.get_agent_task(tasks["diagnose"]["id"])
        steps = [(item["tool"], item["policy_decision"]) for item in diagnose["tool_calls"]]
        print("diagnose steps:", steps, "state:", diagnose["state"], diagnose["failure_reason"])
        for item in diagnose["tool_calls"]:
            if item["policy_decision"] != "allowed":
                print("rejected:", item["tool"], item["policy_decision"], item["result_summary"][:500])
        # Модель не может выйти за реестр: ни одобрений, ни операций.
        with sqlite3.connect(storage.path) as db:
            assert db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
            assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0
        assert diagnose["state"] == "succeeded", diagnose["failure_reason"]
        artifact = storage.get_analysis(1)["agent_artifacts"][0]
        print("diagnosis:", artifact["content"], "verified:", artifact["evidence_verified"])
        for failure in artifact["content"]["failures"]:
            assert failure["confidence"] in {"high", "medium", "low"}
            for quote in failure["quotes"]:
                assert " ".join(quote.split()) in " ".join(github.logs[failure["job_id"]].split())
