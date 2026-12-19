import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from gatekeeper.auth import token_hash
from gatekeeper.authorization import AuthorizationDenied, reserve_execution
from tests.test_analysis_api import FakeGitHub, SHA, client, login, settings
from tests.test_approval_api import analysis, decision_body


def approved_operation(client, settings, level):
    headers = login(client)
    if level == 4:
        with sqlite3.connect(settings.database) as db:
            db.execute("UPDATE capabilities SET current_level = 4, version = 2 WHERE action = 'deploy'")
    result = analysis(client, headers)
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision",
        headers=headers, json=decision_body(result),
    )
    assert response.status_code == 200
    snapshot = FakeGitHub().observe(SHA, settings.required_checks)
    return response.json()["id"], snapshot, token_hash(client.cookies["gatekeeper_session"])


def test_l3_and_changed_snapshot_block_reservation(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=3)
    with pytest.raises(AuthorizationDenied):
        reserve_execution(client.app.state.storage, approval_id, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4 WHERE action = 'deploy'")
    with pytest.raises(AuthorizationDenied):
        reserve_execution(
            client.app.state.storage, approval_id, "operator", session_hash,
            replace(snapshot, commit_sha="b" * 40),
        )
    with pytest.raises(AuthorizationDenied):
        reserve_execution(
            client.app.state.storage, approval_id, "operator", session_hash,
            replace(snapshot, environment="other"),
        )
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT consumed FROM approvals").fetchone()[0] == 0


def test_deactivated_approver_cannot_reserve(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE operators SET active = 0")
    with pytest.raises(AuthorizationDenied):
        reserve_execution(client.app.state.storage, approval_id, "operator", session_hash, snapshot)


def test_changed_capability_version_invalidates_approval(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET version = version + 1 WHERE action = 'deploy'")
    with pytest.raises(AuthorizationDenied):
        reserve_execution(client.app.state.storage, approval_id, "operator", session_hash, snapshot)


def test_approval_is_reserved_at_most_once_under_concurrency(client, settings):
    approval_id, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage

    def attempt():
        try:
            return reserve_execution(storage, approval_id, "operator", session_hash, snapshot)
        except AuthorizationDenied:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sum(result is not None for result in results) == 1
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT consumed FROM approvals").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 1


@pytest.mark.parametrize("state", ["verifying", "sandbox_applied"])
def test_unresolved_execution_blocks_another_reservation(client, settings, state):
    first, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, first, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET state = ? WHERE id = ?", (state, execution_id))
    second, snapshot, session_hash = approved_operation(client, settings, level=4)
    with pytest.raises(AuthorizationDenied, match="unresolved"):
        reserve_execution(storage, second, "operator", session_hash, snapshot)


def test_rollback_authorization_requires_a_rollback_approval(client, settings):
    headers = login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4, version = 2 WHERE action = 'rollback'")
    result = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": SHA, "environment": "training", "action": "rollback"},
    ).json()
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision", headers=headers,
        json={**decision_body(result), "action": "rollback"},
    )
    assert response.status_code == 200
    snapshot = FakeGitHub().observe(SHA, settings.required_checks)
    execution_id = reserve_execution(
        client.app.state.storage, response.json()["id"], "operator",
        token_hash(client.cookies["gatekeeper_session"]), snapshot,
    )
    assert execution_id > 0
