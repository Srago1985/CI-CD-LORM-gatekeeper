import json
import sqlite3

import pytest

from gatekeeper.storage import audit_subject

from tests.test_analysis_api import client, login, settings
from tests.test_approval_api import analysis, decision_body


def test_audit_requires_operator_and_links_decision_to_evidence(client, settings):
    assert client.get("/audit").status_code == 401
    headers = login(client)
    result = analysis(client, headers)
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision",
        headers=headers, json=decision_body(result),
    )
    assert response.status_code == 200
    audit = client.get("/audit")
    assert audit.status_code == 200
    events = audit.json()["events"]
    linked = [event for event in events if event["action_id"] == str(result["recommendation_id"])]
    assert {event["type"] for event in linked} >= {"analysis_created", "decision_recorded"}
    assert all(event["snapshot"]["commit_sha"] == result["snapshot"]["commit_sha"] for event in linked)
    assert all(event["recommendation"]["action"] == "deploy" for event in linked)
    assert all(
        (event["subject_type"], event["subject_id"]) == ("recommendation", result["recommendation_id"])
        for event in linked
    )
    assert next(event for event in linked if event["type"] == "decision_recorded")["actor"] == "operator"
    text = json.dumps(audit.json())
    assert settings.github_token not in text
    assert settings.operator_password not in text
    assert headers["X-CSRF-Token"] not in text
    assert client.get("/audit/view").status_code == 200
    first = client.get("/audit?limit=1").json()
    second = client.get(f"/audit?limit=1&after_id={first['next_after_id']}").json()
    assert first["events"][0]["id"] < second["events"][0]["id"]


def test_audit_storage_failure_is_reported(client, settings):
    login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute("ALTER TABLE audit_events RENAME TO inaccessible_audit_events")
    assert client.get("/audit").status_code == 503


@pytest.mark.parametrize(
    ("action_id", "subject"),
    [
        (None, (None, None)),
        ("12", ("recommendation", 12)),
        ("approval:3", ("approval", 3)),
        ("execution:4", ("execution", 4)),
        ("agent-task:5", ("agent_task", 5)),
        ("agent-artifact:6", ("agent_artifact", 6)),
        ("execution:x", ("unknown", None)),
        ("other:7", ("unknown", None)),
    ],
)
def test_audit_subject_names_the_object_kind(action_id, subject):
    assert audit_subject(action_id) == subject
