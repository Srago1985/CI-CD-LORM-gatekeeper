import httpx
import pytest

from gatekeeper.github_client import GitHubClient, GitHubUnavailable

SHA = "a" * 40
BOUND_STATUS = ({"name": "external", "kind": "status", "source_id": 13, "workflow_id": 301},)


def fixtures(attempt=1, latest_status="completed", conclusion="success"):
    suite = {"id": 101, "head_sha": SHA, "status": latest_status, "app": {"id": 7}}
    run = {
        "id": 201, "workflow_id": 301, "check_suite_id": 101,
        "head_sha": SHA, "run_attempt": attempt, "status": latest_status,
        "conclusion": conclusion, "created_at": "2026-01-01T10:00:00Z",
        "run_started_at": "2026-01-01T10:00:00Z",
    }
    check = {
        "id": 400 + attempt, "name": "tests", "head_sha": SHA, "status": latest_status,
        "conclusion": conclusion, "app": {"id": 7}, "check_suite": {"id": 101},
        "started_at": "2026-01-01T10:00:00Z",
    }
    job = {
        "id": 501, "name": "tests", "status": latest_status, "conclusion": conclusion,
        "run_id": 201, "run_attempt": attempt, "head_sha": SHA,
        "check_run_url": f"https://api.github.com/repos/example/training/check-runs/{check['id']}",
    }
    return suite, run, check, job


def make_client(suite, run, check, job, *, fail_path=None, statuses=()):
    seen = []

    def handle(request):
        seen.append((request.url.path, dict(request.url.params)))
        path = request.url.path
        if fail_path and fail_path in path:
            return httpx.Response(503)
        if path.endswith("/check-runs"):
            page = request.url.params.get("page")
            if page == "1":
                return httpx.Response(
                    200,
                    json={"total_count": 1, "check_runs": []},
                    headers={"Link": '<https://api.github.com/next?page=2>; rel="next"'},
                )
            return httpx.Response(200, json={"total_count": 1, "check_runs": [check]})
        if path.endswith("/check-suites"):
            return httpx.Response(200, json={"total_count": 1, "check_suites": [suite]})
        if path.endswith("/statuses"):
            return httpx.Response(200, json=list(statuses))
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"total_count": 1, "workflow_runs": [run]})
        if path.endswith("/jobs"):
            return httpx.Response(200, json={"total_count": 1, "jobs": [job]})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    client = GitHubClient("example/training", "training", "token", http=http)
    return client, seen


REQUIRED = ({"name": "tests", "kind": "check_run", "source_id": 7},)


def test_required_check_reads_all_pages_and_attempt_identity():
    client, seen = make_client(*fixtures())
    snapshot = client.observe(SHA, REQUIRED)
    assert snapshot.observations[0].status == "completed"
    assert snapshot.observations[0].conclusion == "success"
    assert snapshot.observations[0].run_id == 201
    assert snapshot.observations[0].attempt == 1
    assert any(path.endswith("/check-runs") and params["page"] == "2" for path, params in seen)


def test_new_attempt_replaces_old_even_if_both_successful():
    first, _ = make_client(*fixtures(attempt=1))
    second, _ = make_client(*fixtures(attempt=2))
    old = first.observe(SHA, REQUIRED)
    new = second.observe(SHA, REQUIRED)
    assert old.fingerprint != new.fingerprint
    assert new.observations[0].attempt == 2


def test_new_pending_attempt_does_not_reuse_old_success():
    suite, run, check, job = fixtures(attempt=1)
    run["run_attempt"] = 2
    run["status"] = "in_progress"
    suite["status"] = "in_progress"
    client, _ = make_client(suite, run, check, job)
    observation = client.observe(SHA, REQUIRED).observations[0]
    assert observation.status != "completed" or observation.conclusion != "success"
    assert observation.attempt == 2


def test_wrong_trusted_source_is_unknown():
    client, _ = make_client(*fixtures())
    snapshot = client.observe(SHA, ({"name": "tests", "kind": "check_run", "source_id": 8},))
    assert snapshot.observations[0].status == "unknown"


def test_missing_or_unavailable_data_is_explicit():
    client, _ = make_client(*fixtures(), fail_path="/check-suites")
    with pytest.raises(GitHubUnavailable, match="GitHub"):
        client.observe(SHA, REQUIRED)


def test_job_must_match_exact_run_and_commit():
    suite, run, check, job = fixtures()
    job["head_sha"] = "b" * 40
    client, _ = make_client(suite, run, check, job)
    assert client.observe(SHA, REQUIRED).observations[0].status == "unknown"


def test_status_update_and_ambiguous_timestamp():
    status = {
        "id": 801, "context": "external", "creator": {"id": 13},
        "state": "success", "created_at": "2026-01-01T10:01:00Z",
    }
    required = ({"name": "external", "kind": "status", "source_id": 13},)
    client, _ = make_client(*fixtures(), statuses=[status])
    assert client.observe(SHA, required).observations[0].conclusion == "success"
    client, _ = make_client(*fixtures(), statuses=[status, {**status, "id": 802, "state": "failure"}])
    assert client.observe(SHA, required).observations[0].status == "unknown"


def test_newer_workflow_blocks_old_commit_status():
    status = {
        "id": 801, "context": "external", "creator": {"id": 13},
        "state": "success", "created_at": "2026-01-01T09:00:00Z",
    }
    client, _ = make_client(*fixtures(), statuses=[status])
    observation = client.observe(SHA, BOUND_STATUS).observations[0]
    assert observation.status == "unknown"


def test_running_workflow_blocks_successful_status():
    suite, run, check, job = fixtures()
    run["status"] = "in_progress"
    status = {
        "id": 801, "context": "external", "creator": {"id": 13},
        "state": "success", "created_at": "2026-01-01T10:01:00Z",
    }
    client, _ = make_client(suite, run, check, job, statuses=[status])
    assert client.observe(SHA, BOUND_STATUS).observations[0].status == "unknown"


def test_unrelated_workflow_does_not_block_status():
    """Rerun of another workflow (301) after the status must not block it."""
    suite, run, check, job = fixtures()
    run["status"] = "in_progress"
    run["run_started_at"] = "2026-01-01T11:00:00Z"
    status = {
        "id": 801, "context": "external", "creator": {"id": 13},
        "state": "success", "created_at": "2026-01-01T10:01:00Z",
    }
    for required in (
        ({"name": "external", "kind": "status", "source_id": 13},),
        ({"name": "external", "kind": "status", "source_id": 13, "workflow_id": 999},),
    ):
        if "workflow_id" in required[0]:
            # The status workflow 999 ran before the status and finished.
            extra = {**run, "id": 202, "workflow_id": 999, "status": "completed",
                     "run_started_at": "2026-01-01T09:59:00Z"}
            runs = [run, extra]
        else:
            runs = [run]
        client = runs_client(runs, [status])
        observation = client.observe(SHA, required).observations[0]
        assert observation.status == "completed"
        assert observation.conclusion == "success"


def test_bound_status_without_its_workflow_run_is_unknown():
    status = {
        "id": 801, "context": "external", "creator": {"id": 13},
        "state": "success", "created_at": "2026-01-01T10:01:00Z",
    }
    required = ({"name": "external", "kind": "status", "source_id": 13, "workflow_id": 999},)
    client, _ = make_client(*fixtures(), statuses=[status])
    assert client.observe(SHA, required).observations[0].status == "unknown"


def runs_client(runs, statuses):
    def handle(request):
        path = request.url.path
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 0, "check_runs": []})
        if path.endswith("/check-suites"):
            return httpx.Response(200, json={"total_count": 0, "check_suites": []})
        if path.endswith("/statuses"):
            return httpx.Response(200, json=list(statuses))
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"total_count": len(runs), "workflow_runs": runs})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return GitHubClient("example/training", "training", "token", http=http)


def duplicate_run_client(newer_status="completed"):
    """Two runs of one workflow for one commit (push and pull_request) created in the same second."""
    suite, run, check, job = fixtures()
    suite2 = {**suite, "id": 102, "status": newer_status}
    run2 = {**run, "id": 202, "check_suite_id": 102, "status": newer_status}
    check2 = {**check, "id": 402, "check_suite": {"id": 102}, "status": newer_status}
    job2 = {
        **job, "id": 502, "run_id": 202, "status": newer_status,
        "check_run_url": "https://api.github.com/repos/example/training/check-runs/402",
    }
    jobs = {201: job, 202: job2}

    def handle(request):
        path = request.url.path
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 2, "check_runs": [check, check2]})
        if path.endswith("/check-suites"):
            return httpx.Response(200, json={"total_count": 2, "check_suites": [suite, suite2]})
        if path.endswith("/statuses"):
            return httpx.Response(200, json=[])
        if path.endswith("/actions/runs"):
            # Newer run listed first so the result does not depend on API order.
            return httpx.Response(200, json={"total_count": 2, "workflow_runs": [run2, run]})
        if path.endswith("/jobs"):
            run_id = int(path.split("/actions/runs/")[1].split("/")[0])
            return httpx.Response(200, json={"total_count": 1, "jobs": [jobs[run_id]]})
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handle))
    return GitHubClient("example/training", "training", "token", http=http)


def test_duplicate_runs_with_equal_created_at_pick_newest_run():
    observation = duplicate_run_client().observe(SHA, REQUIRED).observations[0]
    assert observation.status == "completed"
    assert observation.conclusion == "success"
    assert observation.run_id == 202
    assert observation.check_id == 402


def test_duplicate_runs_newest_incomplete_is_not_replaced_by_older_success():
    observation = duplicate_run_client("in_progress").observe(SHA, REQUIRED).observations[0]
    assert observation.status == "unknown"
    assert observation.run_id == 202


# --- Feature 006: environment gate ------------------------------------------------------------

def gate_client(responses):
    seen = []

    def handle(request):
        seen.append((request.method, request.url.path, request.content))
        return responses.get((request.method, request.url.path.rsplit("/", 1)[-1]), httpx.Response(404))

    client = GitHubClient("example/training", "training", "token", http=httpx.Client(transport=httpx.MockTransport(handle)))
    return client, seen


def test_gate_reads_pending_deployments_and_approvals():
    pending = [{"environment": {"id": 7, "name": "training"}, "current_user_can_approve": True}]
    approvals = [{"state": "approved", "comment": "gatekeeper operation 1", "environments": [{"name": "training"}]}]
    client, seen = gate_client({
        ("GET", "pending_deployments"): httpx.Response(200, json=pending),
        ("GET", "approvals"): httpx.Response(200, json=approvals),
    })
    assert client.pending_deployments(123) == pending
    assert client.workflow_run_approvals(123) == approvals
    assert [path for _, path, _ in seen] == [
        "/repos/example/training/actions/runs/123/pending_deployments",
        "/repos/example/training/actions/runs/123/approvals",
    ]


@pytest.mark.parametrize("response", [httpx.Response(503), httpx.Response(200, json={"not": "a list"})])
def test_gate_read_failures_are_unavailable(response):
    client, _ = gate_client({("GET", "pending_deployments"): response})
    with pytest.raises(GitHubUnavailable):
        client.pending_deployments(123)


@pytest.mark.parametrize(("approve", "state"), [(True, "approved"), (False, "rejected")])
def test_gate_review_posts_one_environment(approve, state):
    client, seen = gate_client({("POST", "pending_deployments"): httpx.Response(200, json=[])})
    client.review_pending_deployment(123, 7, approve, "gatekeeper operation 1")
    method, path, body = seen[0]
    assert (method, path) == ("POST", "/repos/example/training/actions/runs/123/pending_deployments")
    assert httpx.Response(200, content=body).json() == {
        "environment_ids": [7], "state": state, "comment": "gatekeeper operation 1",
    }


def test_gate_review_and_cancel_failures_are_unavailable():
    client, _ = gate_client({})
    with pytest.raises(GitHubUnavailable):
        client.review_pending_deployment(123, 7, True, "gatekeeper operation 1")
    with pytest.raises(GitHubUnavailable):
        client.cancel_workflow_run(123)
    with pytest.raises(ValueError):
        client.review_pending_deployment(123, 0, True, "gatekeeper operation 1")


def test_cancel_posts_to_the_run():
    client, seen = gate_client({("POST", "cancel"): httpx.Response(202)})
    client.cancel_workflow_run(123)
    assert seen[0][:2] == ("POST", "/repos/example/training/actions/runs/123/cancel")
