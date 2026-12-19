import sqlite3

import pytest

from gatekeeper.agent.tools import Registry, Tool, ObserveArgs, default_registry, observe_ci
from gatekeeper.authorization import AuthorizationDenied
from tests.agent_helpers import agent_client, agent_settings, fake_github, fake_model, login, settings  # noqa: F401
from tests.fakes import GREEN

AGENT = "agent:fake-model"


def test_default_registry_contains_only_safe_effects_and_levels():
    registry = default_registry()
    assert {tool.effect for tool in registry} <= {"read", "annotate", "propose"}
    assert max(tool.min_level for tool in registry) <= 3
    forbidden = {"approve", "reject", "execute", "initialize_sandbox", "resolve_execution",
                 "promote_capability", "pause", "resume", "rerun"}
    assert not any(word in name for name in registry.names() for word in forbidden)


@pytest.mark.parametrize("effect,level", [("execute", 3), ("decide", 2), ("read", 4), ("propose", 0)])
def test_registry_refuses_dangerous_tools_at_startup(effect, level):
    with pytest.raises(ValueError):
        Registry([Tool("bad", "propose", level, effect, ObserveArgs, observe_ci, "bad")])


def test_registry_refuses_tool_above_its_capability_level():
    with pytest.raises(ValueError):
        Registry([Tool("bad", "observe", 3, "read", ObserveArgs, observe_ci, "bad")])


def test_storage_rejects_agent_actor_in_every_human_decision(agent_client):
    storage = agent_client.app.state.storage
    calls = [
        lambda: storage.record_decision(1, AGENT, "x", decision="approved", action="deploy",
                                        commit_sha=GREEN, environment="training", fingerprint="0" * 64),
        lambda: storage.initialize_sandbox(1, AGENT, "x", None, commit_sha=GREEN,
                                           environment="training", fingerprint="0" * 64),
        lambda: storage.reserve_execution(1, AGENT, "x", None),
        lambda: storage.resolve_execution(1, AGENT, "x", "reason"),
        lambda: storage.promote_capability(action="deploy", actor=AGENT, session_hash="x", reviewed_ids=[1],
                                           min_count=2, min_period_seconds=1, reason="r", confirmations={}),
        lambda: storage.promote_agent_capability("diagnose", AGENT, "x", "reason"),
        lambda: storage.set_agent_paused(False, AGENT, "x"),
        lambda: storage.record_artifact_feedback(1, "confirmed", AGENT, "x"),
    ]
    before = sqlite3.connect(storage.path).execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    for call in calls:
        with pytest.raises(AuthorizationDenied):
            call()
    after = sqlite3.connect(storage.path).execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    assert before == after


def test_agent_capabilities_registered_at_their_levels(agent_client):
    levels = {item["name"]: item["current_level"] for item in agent_client.app.state.storage.list_agent_capabilities()}
    assert levels == {"observe": 1, "diagnose": 2, "propose": 3}


def test_model_change_resets_agent_capabilities(agent_client, agent_settings):
    from dataclasses import replace
    storage = agent_client.app.state.storage
    with sqlite3.connect(storage.path) as db:
        db.execute("UPDATE agent_capabilities SET current_level = 1 WHERE name = 'diagnose'")
    storage.initialize(replace(agent_settings, llm_model="other-model"))
    assert storage.agent_capability_level("diagnose") == 2
    with sqlite3.connect(storage.path) as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE type = 'agent_model_changed'").fetchone()[0] == 1


def test_policy_denies_tool_when_capability_level_is_too_low(agent_client, fake_model, fake_github):
    storage = agent_client.app.state.storage
    with sqlite3.connect(storage.path) as db:
        db.execute("UPDATE agent_capabilities SET current_level = 2 WHERE name = 'propose'")
    fake_github.commits = [GREEN]
    agent_client.app.state.agent_watcher.tick()
    tasks = storage.list_agent_tasks()["tasks"]
    assert tasks[0]["state"] == "failed"
    task = storage.get_agent_task(tasks[0]["id"])
    assert task["tool_calls"][0]["policy_decision"].startswith("denied:capability propose is L2")
    with sqlite3.connect(storage.path) as db:
        assert db.execute("SELECT COUNT(*) FROM recommendations").fetchone()[0] == 0
