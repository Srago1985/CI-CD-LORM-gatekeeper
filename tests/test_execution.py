import base64
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from gatekeeper.github_client import DispatchUnknown, GitHubClient, GitHubUnavailable
from gatekeeper.authorization import AuthorizationDenied, reserve_execution
from gatekeeper.auth import token_hash
from tests.test_analysis_api import FakeGitHub, client, login, settings
from tests.test_approval_api import decision_body
from tests.test_authorization import approved_operation

SHA = "a" * 40


@pytest.mark.parametrize("annotated", [False, True])
def test_immutable_release_tag_resolves_to_trusted_commit(annotated):
    tag_sha = "b" * 40
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/releases/tags/workflow-v1"):
            return httpx.Response(200, json={
                "tag_name": "workflow-v1", "immutable": True, "draft": False,
                "published_at": "2026-01-01T00:00:00Z",
            })
        if request.url.path.endswith("/git/ref/tags/workflow-v1"):
            return httpx.Response(200, json={
                "ref": "refs/tags/workflow-v1",
                "object": {"type": "tag" if annotated else "commit", "sha": tag_sha if annotated else SHA},
            })
        if annotated and request.url.path.endswith(f"/git/tags/{tag_sha}"):
            return httpx.Response(200, json={"sha": tag_sha, "object": {"type": "commit", "sha": SHA}})
        return httpx.Response(404)

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    client.verify_immutable_workflow_release("workflow-v1", SHA)
    assert len(requests) == (3 if annotated else 2)


@pytest.mark.parametrize("release", [
    {"tag_name": "workflow-v1", "draft": False, "published_at": "2026-01-01T00:00:00Z"},
    {"tag_name": "workflow-v1", "immutable": False, "draft": False, "published_at": "2026-01-01T00:00:00Z"},
    {"tag_name": "workflow-v1", "immutable": True, "draft": True, "published_at": "2026-01-01T00:00:00Z"},
    {"tag_name": "workflow-v1", "immutable": True, "draft": False, "published_at": None},
    {"tag_name": "other", "immutable": True, "draft": False, "published_at": "2026-01-01T00:00:00Z"},
])
def test_unverified_release_is_rejected(release):
    client = GitHubClient(
        "example/training", "training", "token",
        http=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=release))),
    )
    with pytest.raises(GitHubUnavailable, match="immutable"):
        client.verify_immutable_workflow_release("workflow-v1", SHA)


def test_immutable_release_tag_with_different_commit_is_rejected():
    def handle(request):
        if "/releases/tags/" in request.url.path:
            return httpx.Response(200, json={
                "tag_name": "workflow-v1", "immutable": True, "draft": False,
                "published_at": "2026-01-01T00:00:00Z",
            })
        return httpx.Response(200, json={
            "ref": "refs/tags/workflow-v1", "object": {"type": "commit", "sha": "b" * 40},
        })

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(GitHubUnavailable, match="trusted commit"):
        client.verify_immutable_workflow_release("workflow-v1", SHA)


def test_annotated_tag_with_mismatched_object_is_rejected():
    tag_sha = "b" * 40

    def handle(request):
        if "/releases/tags/" in request.url.path:
            return httpx.Response(200, json={
                "tag_name": "workflow-v1", "immutable": True, "draft": False,
                "published_at": "2026-01-01T00:00:00Z",
            })
        if "/git/ref/" in request.url.path:
            return httpx.Response(200, json={
                "ref": "refs/tags/workflow-v1", "object": {"type": "tag", "sha": tag_sha},
            })
        return httpx.Response(200, json={"sha": "c" * 40, "object": {"type": "commit", "sha": SHA}})

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(GitHubUnavailable, match="tag object"):
        client.verify_immutable_workflow_release("workflow-v1", SHA)


def test_immutable_release_request_failure_is_rejected():
    client = GitHubClient(
        "example/training", "training", "token",
        http=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404))),
    )
    with pytest.raises(GitHubUnavailable, match="unavailable"):
        client.verify_immutable_workflow_release("workflow-v1", SHA)


def test_dispatch_returns_exact_run_id_and_sends_only_one_request():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json={"workflow_run_id": 123})

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    assert client.dispatch("training-deploy.yml", "training-tag", SHA, 42) == 123
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert b'"operation_id":"42"' in seen[0].content


def test_lost_dispatch_response_is_unknown_and_never_automatically_retried():
    seen = []

    def handle(request):
        seen.append(request)
        raise httpx.ReadTimeout("response lost", request=request)

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(DispatchUnknown):
        client.dispatch("training-deploy.yml", "training-tag", SHA, 42)
    assert len(seen) == 1


def test_run_tracking_rejects_mismatched_identity():
    def handle(request):
        return httpx.Response(200, json={"id": 124, "status": "completed", "conclusion": "success"})

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(GitHubUnavailable, match="identity"):
        client.workflow_run(123)


def test_training_workflow_bytes_must_match_pinned_local_definition():
    workflow = Path(__file__).parents[1] / ".github" / "workflows" / "training-deploy.yml"
    content = workflow.read_bytes()

    def handle(request):
        return httpx.Response(200, json={
            "encoding": "base64", "content": base64.b64encode(content).decode(),
        })

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    client.verify_training_workflow("training-deploy.yml", "b" * 40)


def test_changed_training_workflow_is_rejected():
    def handle(request):
        return httpx.Response(200, json={
            "encoding": "base64", "content": base64.b64encode(b"untrusted").decode(),
        })

    client = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    with pytest.raises(GitHubUnavailable, match="trusted"):
        client.verify_training_workflow("training-deploy.yml", "b" * 40)


def test_dispatch_attempt_and_run_id_are_recorded_once(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    with pytest.raises(AuthorizationDenied):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    storage.record_dispatch_run(execution_id, 123)
    with pytest.raises(AuthorizationDenied):
        storage.record_dispatch_run(execution_id, 124)
    execution = storage.get_execution(execution_id)
    assert execution["state"] == "running"
    assert execution["github_run_id"] == 123
    with sqlite3.connect(settings.database) as db:
        assert db.execute(
            "SELECT type FROM audit_events WHERE type IN ('dispatch_started', 'dispatch_accepted') ORDER BY id"
        ).fetchall() == [("dispatch_started",), ("dispatch_accepted",)]


def test_dispatch_start_requires_fresh_authorization_and_audit(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET version = version + 1 WHERE action = 'deploy'")
    with pytest.raises(AuthorizationDenied):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET version = version - 1 WHERE action = 'deploy'")
    with pytest.raises(AuthorizationDenied):
        storage.begin_dispatch(
            execution_id, "operator", session_hash, replace(snapshot, commit_sha="b" * 40)
        )
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_dispatch BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'dispatch_started' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    assert storage.get_execution(execution_id)["state"] == "reserved"


def test_dispatch_result_audit_failure_requires_manual_review(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_dispatch_result BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'dispatch_accepted' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.record_dispatch_run(execution_id, 123)
    execution = storage.get_execution(execution_id)
    assert execution["state"] == "dispatching"
    assert execution["github_run_id"] is None
    with pytest.raises(AuthorizationDenied):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    storage.resolve_execution(execution_id, "operator", session_hash, "Reviewed uncertain dispatch")
    assert storage.get_execution(execution_id)["state"] == "reviewed"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3


def test_dispatch_start_rechecks_operator_session(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (session_hash,))
    with pytest.raises(AuthorizationDenied, match="session"):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    assert storage.get_execution(execution_id)["state"] == "reserved"


def test_uncertain_dispatch_is_recorded_and_demoted_without_retry(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    calls = []

    def handle(request):
        calls.append(request)
        raise httpx.ReadTimeout("response lost", request=request)

    github = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    try:
        github.dispatch("training-deploy.yml", "training-tag", SHA, execution_id)
    except DispatchUnknown:
        storage.record_incident(execution_id, "dispatch_unknown", "Dispatch response unavailable")
    assert len(calls) == 1
    assert storage.get_execution(execution_id)["state"] == "dispatch_unknown"
    with pytest.raises(AuthorizationDenied):
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3


def verifying_deployment(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
    storage.record_dispatch_run(execution_id, 123)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE executions SET state = 'verifying' WHERE id = ?", (execution_id,))
    return storage, execution_id, snapshot, session_hash


def test_sandbox_application_is_atomic_and_cannot_be_repeated(client, settings):
    storage, execution_id, snapshot, session_hash = verifying_deployment(client, settings)
    storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status, revision FROM sandbox").fetchone() == (
            SHA, "unverified", 1,
        )
        assert db.execute("SELECT state, actual_sha FROM executions").fetchone() == (
            "sandbox_applied", SHA,
        )
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'sandbox_applied'"
        ).fetchone()[0] == 1
    with pytest.raises(AuthorizationDenied):
        storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 1)


@pytest.mark.parametrize("change", ["ci", "revision", "session", "capability"])
def test_sandbox_application_rechecks_authorization_and_context(client, settings, change):
    storage, execution_id, snapshot, session_hash = verifying_deployment(client, settings)
    with sqlite3.connect(settings.database) as db:
        if change == "revision":
            db.execute("UPDATE sandbox SET revision = 1")
        elif change == "session":
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (session_hash,))
        elif change == "capability":
            db.execute("UPDATE capabilities SET version = version + 1 WHERE action = 'deploy'")
    if change == "ci":
        observation = replace(snapshot.observations[0], attempt=99)
        snapshot = replace(snapshot, observations=(observation,))
    with pytest.raises(AuthorizationDenied):
        storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] is None
        assert db.execute("SELECT state FROM executions").fetchone()[0] == "verifying"


@pytest.mark.parametrize("change", ["state", "run", "rollback"])
def test_sandbox_application_requires_verifying_deployment_and_run_id(client, settings, change):
    if change == "rollback":
        headers = login(client)
        with sqlite3.connect(settings.database) as db:
            db.execute("UPDATE capabilities SET current_level = 4, version = 2 WHERE action = 'rollback'")
        result = client.post(
            "/analyses", headers=headers,
            json={"commit_sha": SHA, "environment": "training", "action": "rollback"},
        ).json()
        approval = client.post(
            f"/recommendations/{result['recommendation_id']}/decision", headers=headers,
            json={**decision_body(result), "action": "rollback"},
        ).json()["id"]
        session_hash = token_hash(client.cookies["gatekeeper_session"])
        snapshot = FakeGitHub().observe(SHA, settings.required_checks)
        storage = client.app.state.storage
        execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
        storage.begin_dispatch(execution_id, "operator", session_hash, snapshot)
        storage.record_dispatch_run(execution_id, 123)
        with sqlite3.connect(settings.database) as db:
            db.execute("UPDATE executions SET state = 'verifying' WHERE id = ?", (execution_id,))
    else:
        storage, execution_id, snapshot, session_hash = verifying_deployment(client, settings)
        with sqlite3.connect(settings.database) as db:
            if change == "state":
                db.execute("UPDATE executions SET state = 'running' WHERE id = ?", (execution_id,))
            else:
                db.execute("UPDATE executions SET github_run_id = NULL WHERE id = ?", (execution_id,))
    with pytest.raises(AuthorizationDenied):
        storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == (None, 0)


def test_sandbox_application_is_single_use_under_concurrency(client, settings):
    storage, execution_id, snapshot, session_hash = verifying_deployment(client, settings)

    def attempt():
        try:
            storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 0)
            return True
        except AuthorizationDenied:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == [False, True]
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == (SHA, 1)


def test_sandbox_application_rolls_back_if_audit_fails(client, settings):
    storage, execution_id, snapshot, session_hash = verifying_deployment(client, settings)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_sandbox BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'sandbox_applied' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.apply_sandbox_for_execution(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == (None, 0)
        assert db.execute("SELECT state, actual_sha FROM executions").fetchone() == ("verifying", None)
