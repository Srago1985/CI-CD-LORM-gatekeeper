import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from gatekeeper.authorization import reserve_execution
from gatekeeper.auth import token_hash
from gatekeeper.storage import DecisionConflict
from tests.test_analysis_api import FakeGitHub, SHA, client, login, settings
from tests.test_approval_api import decision_body
from tests.test_authorization import approved_operation


def test_new_capabilities_start_at_l3(client, settings):
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT action, current_level FROM capabilities ORDER BY action"
        ).fetchall() == [("deploy", 3), ("rollback", 3)]


@pytest.mark.parametrize("outcome", ["failed", "unverifiable", "incident", "dispatch_unknown"])
def test_failure_demotes_and_records_incident_atomically(client, settings, outcome):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval_id, "operator", session_hash, snapshot)
    storage.record_incident(execution_id, outcome, "verification unavailable")
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT current_level, version, downgraded_at FROM capabilities WHERE action = 'deploy'"
        ).fetchone()[:2] == (3, 3)
        assert db.execute("SELECT state FROM executions WHERE id = ?", (execution_id,)).fetchone()[0] == outcome
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'capability_demoted'"
        ).fetchone()[0] == 1


def test_incident_is_not_partially_committed_when_audit_fails(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval_id, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_demotion BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'capability_demoted' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.record_incident(execution_id, "failed", "verification failed")
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT state FROM executions").fetchone()[0] == "reserved"
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'deploy'"
        ).fetchone()[0] == 4


def test_rollback_failure_demotes_only_rollback_capability(client, settings):
    headers = login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4, version = 2")
    result = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": SHA, "environment": "training", "action": "rollback"},
    ).json()
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision",
        headers=headers, json={**decision_body(result), "action": "rollback"},
    )
    snapshot = FakeGitHub().observe(SHA, settings.required_checks)
    storage = client.app.state.storage
    execution_id = reserve_execution(
        storage, response.json()["id"], "operator",
        token_hash(client.cookies["gatekeeper_session"]), snapshot,
    )
    storage.record_incident(execution_id, "failed", "simulated failure")
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT action, current_level FROM capabilities ORDER BY action"
        ).fetchall() == [("deploy", 4), ("rollback", 3)]


def test_changed_required_checks_demote_and_invalidate_old_policy(client, settings):
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4 WHERE action = 'deploy'")
    changed = replace(
        settings,
        required_checks=({"name": "new-tests", "kind": "check_run", "source_id": 1},),
    )
    client.app.state.storage.initialize(changed)
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT current_level, version FROM capabilities WHERE action = 'deploy'"
        ).fetchone() == (3, 2)
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'check_policy_changed'"
        ).fetchone()[0] == 1
    headers = login(client)
    assert client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
    ).status_code == 409


def test_promotion_requires_new_history_and_human_review(client, settings):
    settings = replace(settings, promotion_min_count=2, promotion_min_period_seconds=60)
    client.app.state.storage.initialize(settings)
    headers = login(client)
    baseline = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"},
    ).json()
    assert client.post(
        "/sandbox/initialize", headers=headers,
        json={
            "recommendation_id": baseline["recommendation_id"], "commit_sha": SHA,
            "environment": "training", "snapshot_fingerprint": baseline["snapshot"]["fingerprint"],
            "acknowledged": True,
        },
    ).status_code == 200
    session_hash = token_hash(client.cookies["gatekeeper_session"])
    ids = []
    for _ in range(2):
        response = client.post(
            "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"}
        )
        ids.append(response.json()["recommendation_id"])
    storage = client.app.state.storage
    arguments = {
        "action": "deploy", "actor": "operator", "session_hash": session_hash,
        "reviewed_ids": ids, "min_count": 2, "min_period_seconds": 60,
        "reason": "Reviewed recommendations and operational safeguards",
        "confirmations": {
            "diagnoses": True, "risks": True, "approval": True, "bounds": True, "rollback": True,
        },
    }
    with pytest.raises(DecisionConflict):
        storage.promote_capability(**arguments)

    now = datetime.now(timezone.utc)
    with sqlite3.connect(settings.database) as db:
        for recommendation_id, age in zip(ids, (180, 90)):
            db.execute(
                "UPDATE audit_events SET timestamp = ? WHERE type = 'analysis_created' AND action_id = ?",
                ((now - timedelta(seconds=age)).isoformat(), str(recommendation_id)),
            )
        db.execute(
            "UPDATE capabilities SET downgraded_at = ? WHERE action = 'deploy'",
            ((now - timedelta(seconds=120)).isoformat(),),
        )
    with pytest.raises(DecisionConflict):
        storage.promote_capability(**arguments)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "UPDATE capabilities SET downgraded_at = ? WHERE action = 'deploy'",
            ((now - timedelta(seconds=240)).isoformat(),),
        )
    with pytest.raises(DecisionConflict):
        storage.promote_capability(**{**arguments, "confirmations": {**arguments["confirmations"], "risks": False}})
    result = storage.promote_capability(**arguments)
    assert result["current_level"] == 4
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'capability_promoted'"
        ).fetchone()[0] == 1


def test_promotion_policy_change_demotes_and_old_policy_cannot_promote(client, settings):
    settings = replace(settings, promotion_min_count=2, promotion_min_period_seconds=60)
    storage = client.app.state.storage
    storage.initialize(settings)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4 WHERE action = 'deploy'")
    storage.initialize(replace(settings, promotion_min_count=3))
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
    with pytest.raises(DecisionConflict, match="policy"):
        storage.promote_capability(
            action="deploy", actor="operator", session_hash="invalid", reviewed_ids=[1],
            min_count=2, min_period_seconds=60, reason="Review", confirmations={
                "diagnoses": True, "risks": True, "approval": True, "bounds": True, "rollback": True,
            },
        )


def test_promotion_api_requires_session_csrf_and_configured_policy(client):
    payload = {
        "reviewed_ids": [1], "reason": "Human review", "confirmations": {
            "diagnoses": True, "risks": True, "approval": True, "bounds": True, "rollback": True,
        },
    }
    assert client.get("/capabilities").status_code == 401
    assert client.post("/capabilities/deploy/promotion", json=payload).status_code == 401
    headers = login(client)
    assert client.post("/capabilities/deploy/promotion", json=payload).status_code == 403
    assert client.post("/capabilities/deploy/promotion", headers=headers, json=payload).status_code == 503
    assert client.post(
        "/capabilities/deploy/promotion", headers=headers,
        json={**payload, "confirmations": {**payload["confirmations"], "rollback": False}},
    ).status_code == 422
