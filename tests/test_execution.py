import base64
import io
import json
import sqlite3
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from gatekeeper.github_client import DispatchUnknown, GitHubClient, GitHubUnavailable
from gatekeeper.authorization import AuthorizationDenied, reserve_execution
from gatekeeper.auth import token_hash
from gatekeeper.storage import Storage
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


@pytest.mark.parametrize("scenario", [
    "valid", "wrong_result", "bad_archive", "untrusted_redirect", "oversize_download", "http_encoding",
])
def test_workflow_artifact_is_bounded_and_matches_operation(scenario):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "unexpected.json" if scenario == "bad_archive" else "gatekeeper-result.json",
            json.dumps({"operation_id": "43" if scenario == "wrong_result" else "42", "commit_sha": SHA}),
        )
    seen = []

    def handle(request):
        seen.append(request)
        if request.url.path.endswith("/runs/123/artifacts"):
            return httpx.Response(200, json={
                "total_count": 1,
                "artifacts": [{"id": 9, "name": "gatekeeper-result", "expired": False, "size_in_bytes": 100}],
            })
        if request.url.path.endswith("/artifacts/9/zip"):
            host = "attacker.example" if scenario == "untrusted_redirect" else "training.blob.core.windows.net"
            return httpx.Response(302, headers={"Location": f"https://{host}/artifact"})
        body = b"x" * 1_048_577 if scenario == "oversize_download" else buffer.getvalue()
        headers = {"Content-Encoding": "gzip"} if scenario == "http_encoding" else {}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))

    github = GitHubClient(
        "example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle))
    )
    if scenario == "valid":
        github.verify_workflow_artifact(123, 42, SHA)
        assert seen[-1].url.host == "training.blob.core.windows.net"
        # Azure rejects an empty Authorization header: it must be absent.
        assert "authorization" not in seen[-1].headers
    else:
        with pytest.raises(GitHubUnavailable):
            github.verify_workflow_artifact(123, 42, SHA)
        if scenario == "untrusted_redirect":
            assert len(seen) == 2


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


def test_local_sandbox_uses_reserved_approval_without_github_dispatch(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status, revision FROM sandbox").fetchone() == (
            SHA, "unverified", 1,
        )
        assert db.execute("SELECT state, actual_sha, github_run_id FROM executions").fetchone() == (
            "sandbox_applied", SHA, None,
        )
        assert db.execute(
            "SELECT result FROM audit_events WHERE type = 'local_sandbox_applied'"
        ).fetchone() == ("unverified",)
    with pytest.raises(AuthorizationDenied):
        storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 1)


@pytest.mark.parametrize("change", ["ci", "session", "capability", "revision", "run", "audit"])
def test_local_sandbox_fails_closed(client, settings, change):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    with sqlite3.connect(settings.database) as db:
        if change == "session":
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (session_hash,))
        elif change == "capability":
            db.execute("UPDATE capabilities SET current_level = 3 WHERE action = 'deploy'")
        elif change == "revision":
            db.execute("UPDATE sandbox SET revision = 1")
        elif change == "run":
            db.execute("UPDATE executions SET github_run_id = 123 WHERE id = ?", (execution_id,))
        elif change == "audit":
            db.execute(
                "CREATE TRIGGER reject_local BEFORE INSERT ON audit_events "
                "WHEN NEW.type = 'local_sandbox_applied' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
            )
    if change == "ci":
        snapshot = replace(snapshot, observations=(replace(snapshot.observations[0], attempt=99),))
    with pytest.raises(sqlite3.IntegrityError if change == "audit" else AuthorizationDenied):
        storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] is None
        assert db.execute("SELECT state FROM executions").fetchone()[0] == "reserved"


def test_local_sandbox_is_single_use_under_concurrency(client, settings):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)

    def attempt():
        try:
            storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 0)
            return True
        except AuthorizationDenied:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == [False, True]
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == (SHA, 1)


@pytest.mark.parametrize("changed", [False, True])
def test_local_completion_checks_post_action_ci_and_sandbox(client, settings, changed):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 0)
    if changed:
        snapshot = replace(snapshot, observations=(replace(snapshot.observations[0], attempt=99),))
    result = storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, 1)
    assert result == ("incident" if changed else "verified_success")
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT state FROM executions").fetchone()[0] == result
        assert db.execute("SELECT health_status FROM sandbox").fetchone()[0] == (
            "unverified" if changed else "healthy"
        )
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == (
            3 if changed else 4
        )


@pytest.mark.parametrize("change", ["sandbox", "audit"])
def test_local_completion_does_not_claim_success_on_mismatch_or_audit_failure(client, settings, change):
    approval, snapshot, session_hash = approved_operation(client, settings, level=4)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval, "operator", session_hash, snapshot)
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, 0)
    with sqlite3.connect(settings.database) as db:
        if change == "sandbox":
            db.execute("UPDATE sandbox SET revision = revision + 1")
        else:
            db.execute(
                "CREATE TRIGGER reject_local_verification BEFORE INSERT ON audit_events "
                "WHEN NEW.type = 'local_sandbox_verified' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
            )
    if change == "audit":
        with pytest.raises(sqlite3.IntegrityError):
            storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, 1)
    else:
        assert storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, 2) == "incident"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT state FROM executions").fetchone()[0] == (
            "sandbox_applied" if change == "audit" else "incident"
        )
        assert db.execute("SELECT health_status FROM sandbox").fetchone()[0] == "unverified"


def test_existing_database_gains_sandbox_revision(settings, tmp_path):
    settings = replace(settings, database=tmp_path / "existing.sqlite3")
    with sqlite3.connect(settings.database) as db:
        db.execute(
            """CREATE TABLE executions (
                   id INTEGER PRIMARY KEY, approval_id INTEGER NOT NULL UNIQUE,
                   state TEXT NOT NULL, snapshot_fingerprint TEXT NOT NULL, github_run_id INTEGER UNIQUE,
                   actual_sha TEXT, outcome TEXT, timestamp TEXT NOT NULL DEFAULT ''
               )"""
        )
        db.execute(
            "INSERT INTO executions (id, approval_id, state, snapshot_fingerprint, actual_sha, outcome) "
            "VALUES (1, 2, 'verified_success', 'old-fingerprint', ?, 'old outcome')",
            ("a" * 40,),
        )
    storage = Storage(settings.database)
    storage.initialize(settings)
    storage.initialize(settings)
    with sqlite3.connect(settings.database) as db:
        assert {"sandbox_revision", "execution_mode"} <= {
            row[1] for row in db.execute("PRAGMA table_info(executions)")
        }
        assert db.execute(
            "SELECT id, approval_id, state, snapshot_fingerprint, actual_sha, outcome, "
            "sandbox_revision, execution_mode FROM executions"
        ).fetchone() == (1, 2, "verified_success", "old-fingerprint", "a" * 40, "old outcome", None, None)


def local_operation(client, settings, sha, action, revision):
    headers = login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4 WHERE action = ?", (action,))
    response = client.post(
        "/analyses", headers=headers,
        json={"commit_sha": sha, "environment": "training", "action": action},
    )
    assert response.status_code == 200
    result = response.json()
    approval = client.post(
        f"/recommendations/{result['recommendation_id']}/decision", headers=headers,
        json={**decision_body(result), "action": action},
    )
    assert approval.status_code == 200
    session_hash = token_hash(client.cookies["gatekeeper_session"])
    snapshot = FakeGitHub().observe(sha, settings.required_checks)
    storage = client.app.state.storage
    execution_id = reserve_execution(storage, approval.json()["id"], "operator", session_hash, snapshot)
    return storage, execution_id, snapshot, session_hash, revision


def local_deploy(client, settings, sha, revision):
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, sha, "deploy", revision
    )
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    assert storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, revision + 1) == (
        "verified_success"
    )


def test_local_rollback_restores_previous_verified_state_and_demotes(client, settings):
    local_deploy(client, settings, "a" * 40, 0)
    local_deploy(client, settings, "b" * 40, 1)
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, "a" * 40, "rollback", 2
    )
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (
            "a" * 40, "unverified",
        )
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'rollback'"
        ).fetchone()[0] == 3
    assert storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, 3) == (
        "verified_success"
    )
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT state FROM executions WHERE id = ?", (execution_id,)).fetchone()[0] == (
            "verified_success"
        )
        # Вызванный откат понижает и деплой (LORM: undo invoked).
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'deploy'"
        ).fetchone()[0] == 3
        assert db.execute(
            "SELECT COUNT(*) FROM audit_events WHERE type = 'capability_demoted'"
        ).fetchone()[0] == 2


@pytest.mark.parametrize("target", ["unknown", "older", "current"])
def test_local_rollback_rejects_non_previous_verified_target(client, settings, target):
    local_deploy(client, settings, "a" * 40, 0)
    local_deploy(client, settings, "b" * 40, 1)
    local_deploy(client, settings, "c" * 40, 2)
    sha = {"unknown": "d" * 40, "older": "a" * 40, "current": "c" * 40}[target]
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, sha, "rollback", 3
    )
    with pytest.raises(AuthorizationDenied):
        storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == ("c" * 40, 3)
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'rollback'"
        ).fetchone()[0] == 4


def test_local_rollback_demotion_and_application_roll_back_together_on_audit_failure(client, settings):
    local_deploy(client, settings, "a" * 40, 0)
    local_deploy(client, settings, "b" * 40, 1)
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, "a" * 40, "rollback", 2
    )
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_rollback_demotion BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'capability_demoted' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == ("b" * 40, 2)
        assert db.execute("SELECT state FROM executions WHERE id = ?", (execution_id,)).fetchone()[0] == "reserved"
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'rollback'"
        ).fetchone()[0] == 4


def test_local_rollback_without_previous_state_is_rejected(client, settings):
    local_deploy(client, settings, "a" * 40, 0)
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, "b" * 40, "rollback", 1
    )
    with pytest.raises(AuthorizationDenied, match="previous verified"):
        storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == ("a" * 40, 1)


def test_local_rollback_changed_ci_after_action_is_incident(client, settings):
    local_deploy(client, settings, "a" * 40, 0)
    local_deploy(client, settings, "b" * 40, 1)
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, "a" * 40, "rollback", 2
    )
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    changed = replace(snapshot, observations=(replace(snapshot.observations[0], attempt=99),))
    assert storage.verify_local_sandbox(execution_id, "operator", session_hash, changed, 3) == "incident"
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status FROM sandbox").fetchone() == (
            "a" * 40, "unverified",
        )
        assert db.execute("SELECT state FROM executions WHERE id = ?", (execution_id,)).fetchone()[0] == "incident"
        assert db.execute(
            "SELECT current_level FROM capabilities WHERE action = 'rollback'"
        ).fetchone()[0] == 3


@pytest.mark.parametrize(
    ("failure_at", "expected_state", "deployed_sha", "level"),
    [(None, "verified_success", SHA, 4), (2, "blocked", "d" * 40, 4), (3, "unverifiable", SHA, 3)],
)
def test_local_executor_handles_ci_unavailability_without_dispatch(
    client, settings, failure_at, expected_state, deployed_sha, level
):
    from gatekeeper.execution import execute_local

    initialize_test_baseline(client)
    approval, _, session_hash = approved_operation(client, settings, level=4)

    class Observer(FakeGitHub):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def observe(self, sha, required):
            self.calls += 1
            if self.calls == failure_at:
                raise GitHubUnavailable("Unavailable")
            return super().observe(sha, required)

    observer = Observer()
    result = execute_local(client.app.state.storage, observer, settings, approval, "operator", session_hash)
    assert result["state"] == expected_state
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == deployed_sha
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == level
        assert db.execute("SELECT github_run_id FROM executions").fetchone()[0] is None


@pytest.mark.parametrize(("changed_at", "state"), [(2, "blocked"), (3, "incident")])
def test_local_executor_detects_ci_changes_before_and_after_action(client, settings, changed_at, state):
    from gatekeeper.execution import execute_local

    initialize_test_baseline(client)
    approval, _, session_hash = approved_operation(client, settings, level=4)

    class Observer(FakeGitHub):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def observe(self, sha, required):
            self.calls += 1
            snapshot = super().observe(sha, required)
            if self.calls == changed_at:
                return replace(snapshot, observations=(replace(snapshot.observations[0], attempt=99),))
            return snapshot

    result = execute_local(client.app.state.storage, Observer(), settings, approval, "operator", session_hash)
    assert result["state"] == state
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == ("d" * 40 if state == "blocked" else SHA)
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == (
            4 if state == "blocked" else 3
        )


def test_local_executor_unavailable_ci_before_reservation_does_not_consume_approval(client, settings):
    from gatekeeper.execution import execute_local

    initialize_test_baseline(client)
    approval, _, session_hash = approved_operation(client, settings, level=4)
    with pytest.raises(GitHubUnavailable):
        execute_local(client.app.state.storage, FakeGitHub(fail=True), settings, approval, "operator", session_hash)
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT consumed FROM approvals WHERE id = ?", (approval,)).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM executions").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("event", "state", "deployed_sha"),
    [("execution_reserved", None, "d" * 40), ("local_sandbox_verified", "sandbox_applied", SHA)],
)
def test_local_executor_audit_failure_never_reports_success(client, settings, event, state, deployed_sha):
    from gatekeeper.execution import execute_local

    initialize_test_baseline(client)
    approval, _, session_hash = approved_operation(client, settings, level=4)
    with sqlite3.connect(settings.database) as db:
        db.execute(
            f"CREATE TRIGGER reject_execution_audit BEFORE INSERT ON audit_events "
            f"WHEN NEW.type = '{event}' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        execute_local(client.app.state.storage, FakeGitHub(), settings, approval, "operator", session_hash)
    with sqlite3.connect(settings.database) as db:
        row = db.execute("SELECT state FROM executions").fetchone()
        assert (row[0] if row else None) == state
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == deployed_sha


def baseline_body(result):
    return {
        "recommendation_id": result["recommendation_id"],
        "commit_sha": result["snapshot"]["commit_sha"],
        "environment": result["snapshot"]["environment"],
        "snapshot_fingerprint": result["snapshot"]["fingerprint"],
        "acknowledged": True,
    }


def initialize_test_baseline(client):
    headers = login(client)
    result = client.post(
        "/analyses", headers=headers, json={"commit_sha": "d" * 40, "environment": "training"},
    ).json()
    assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(result)).status_code == 200


def test_initialize_sandbox_requires_human_and_records_verified_baseline(client, settings):
    headers = login(client)
    result = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"},
    ).json()
    body = baseline_body(result)
    assert client.post("/sandbox/initialize", json=body).status_code == 403
    assert client.post(
        "/sandbox/initialize", headers=headers, json={**body, "commit_sha": "b" * 40},
    ).status_code == 409
    response = client.post("/sandbox/initialize", headers=headers, json=body)
    assert response.status_code == 200
    assert response.json()["deployed_sha"] == SHA
    assert client.post("/sandbox/initialize", headers=headers, json=body).status_code == 409
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, health_status, revision FROM sandbox").fetchone() == (
            SHA, "healthy", 1,
        )
        assert db.execute("SELECT COUNT(*) FROM audit_events WHERE type = 'sandbox_initialized'").fetchone()[0] == 1


def test_initialize_sandbox_blocks_unavailable_ci_and_audit_failure(client, settings):
    headers = login(client)
    result = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"},
    ).json()
    client.app.state.github = FakeGitHub(fail=True)
    assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(result)).status_code == 503
    client.app.state.github = FakeGitHub()
    with sqlite3.connect(settings.database) as db:
        db.execute(
            "CREATE TRIGGER reject_initialization BEFORE INSERT ON audit_events "
            "WHEN NEW.type = 'sandbox_initialized' BEGIN SELECT RAISE(ABORT, 'no audit'); END"
        )
    assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(result)).status_code == 503
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT deployed_sha, revision FROM sandbox").fetchone() == (None, 0)


def test_baseline_becomes_rollback_target_and_invalidates_old_approvals(client, settings):
    headers = login(client)
    with sqlite3.connect(settings.database) as db:
        db.execute("UPDATE capabilities SET current_level = 4 WHERE action = 'deploy'")
    result = client.post(
        "/analyses", headers=headers, json={"commit_sha": SHA, "environment": "training"},
    ).json()
    approval = client.post(
        f"/recommendations/{result['recommendation_id']}/decision", headers=headers,
        json=decision_body(result),
    ).json()["id"]
    assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(result)).status_code == 200
    with sqlite3.connect(settings.database) as db:
        assert db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0] == 3
    session_hash = token_hash(client.cookies["gatekeeper_session"])
    snapshot = FakeGitHub().observe(SHA, settings.required_checks)
    with pytest.raises(AuthorizationDenied):
        reserve_execution(client.app.state.storage, approval, "operator", session_hash, snapshot)
    local_deploy(client, settings, "b" * 40, 1)
    storage, execution_id, snapshot, session_hash, revision = local_operation(
        client, settings, SHA, "rollback", 2
    )
    storage.apply_local_sandbox(execution_id, "operator", session_hash, snapshot, revision)
    assert storage.verify_local_sandbox(execution_id, "operator", session_hash, snapshot, 3) == "verified_success"
