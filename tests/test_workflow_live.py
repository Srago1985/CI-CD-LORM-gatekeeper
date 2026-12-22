"""Opt-in live check of feature 004: the background workflow wait.

Runs the real application (lifespan, WorkflowTracker thread, real GitHubClient)
on a throwaway database and drives it over HTTP like an operator. Each test
dispatches training-deploy.yml once on the training repository.

    GK_LIVE_GITHUB_TEST=true and GK_LIVE_GITHUB_DISPATCH=true

Requires GK_REPOSITORY, GK_GITHUB_TOKEN, GK_WORKFLOW_REF, GK_WORKFLOW_SHA and
GK_REQUIRED_CHECKS, as tests/test_github_live.py. Two recent commits of
GK_AGENT_BRANCH (default main) with completed, successful required checks are
used as baseline and deployment target. GK_ENVIRONMENT, if set, must be
'training'. The local gatekeeper.sqlite3 is not touched.

The tests run in file order and share one database: the setup promotes deploy
to L4, each test then deploys the commit the sandbox does not hold yet.
"""
import json
import os
import sqlite3
import time
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubClient

pytestmark = pytest.mark.skipif(
    os.environ.get("GK_LIVE_GITHUB_TEST", "").lower() != "true"
    or os.environ.get("GK_LIVE_GITHUB_DISPATCH", "").lower() != "true",
    reason="live workflow checks are opt-in: set GK_LIVE_GITHUB_TEST=true and GK_LIVE_GITHUB_DISPATCH=true",
)

PASSWORD = "live-check-password-004"
TERMINAL = {"verified_success", "failed", "unverifiable", "dispatch_unknown", "incident", "blocked", "reviewed"}
# A run usually finishes in well under a minute; the limit only guards against a hang.
STATE_LIMIT_SECONDS = 900


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        pytest.skip(f"live workflow checks require {name}")
    return value


def _green_commits(settings: Settings, branch: str) -> list[str]:
    client = GitHubClient(settings.repository, "training", settings.github_token, timeout=30)
    try:
        green = []
        for sha in client.list_recent_commits(branch, 10):
            snapshot = client.observe(sha, settings.required_checks)
            if snapshot.observations and all(
                item.status == "completed" and item.conclusion == "success" for item in snapshot.observations
            ):
                green.append(sha)
            if len(green) == 2:
                return green
    finally:
        client.close()
    pytest.skip(f"two recent commits with successful required checks are needed on {branch}")


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    if os.environ.get("GK_ENVIRONMENT", "training") != "training":
        pytest.fail("live workflow checks must only target the training environment")
    ref = _required("GK_WORKFLOW_REF")
    if not ref.startswith("refs/tags/") or len(ref) <= len("refs/tags/"):
        pytest.fail("GK_WORKFLOW_REF must be a qualified tag ref")
    settings = Settings(
        database=tmp_path_factory.mktemp("live004") / "live.sqlite3",
        repository=_required("GK_REPOSITORY"),
        environment="training",
        required_checks=tuple(json.loads(_required("GK_REQUIRED_CHECKS"))),
        github_token=_required("GK_GITHUB_TOKEN"),
        operator_name="operator",
        operator_password=PASSWORD,
        promotion_min_count=2,
        promotion_min_period_seconds=2,
        workflow_dispatch_enabled=True,
        workflow_ref=ref,
        workflow_sha=_required("GK_WORKFLOW_SHA"),
        workflow_poll_seconds=3,
    )
    baseline, target = _green_commits(settings, os.environ.get("GK_AGENT_BRANCH") or "main")
    with running_app(settings) as op:
        result = op.analyze(baseline)
        op.post("/sandbox/initialize", {**op.context(result), "recommendation_id": result["recommendation_id"]})
        ids = [op.analyze(target)["recommendation_id"]]
        time.sleep(settings.promotion_min_period_seconds + 1)
        ids.append(op.analyze(target)["recommendation_id"])
        op.post("/capabilities/deploy/promotion", {
            "reviewed_ids": ids, "reason": "Live check of the background workflow wait",
            "confirmations": {key: True for key in ("diagnoses", "risks", "approval", "bounds", "rollback")},
        })
        assert op.deploy_level() == 4
    return {"settings": settings, "commits": (baseline, target)}


class Operator:
    def __init__(self, client: TestClient):
        self.client = client
        self.login()

    def login(self):
        response = self.client.post("/session", json={"name": "operator", "password": PASSWORD})
        assert response.status_code == 200, response.text
        self.headers = {"X-CSRF-Token": response.json()["csrf_token"]}

    def post(self, path, body=None):
        response = self.client.post(path, headers=self.headers, json=body)
        assert response.status_code == 200, f"POST {path}: {response.status_code} {response.text}"
        return response.json()

    def get(self, path):
        response = self.client.get(path)
        assert response.status_code == 200, f"GET {path}: {response.status_code} {response.text}"
        return response.json()

    @staticmethod
    def context(result):
        snapshot = result["snapshot"]
        return {
            "commit_sha": snapshot["commit_sha"], "environment": snapshot["environment"],
            "snapshot_fingerprint": snapshot["fingerprint"], "acknowledged": True,
        }

    def analyze(self, sha):
        return self.post("/analyses", {"commit_sha": sha, "environment": "training", "action": "deploy"})

    def start_deploy(self, sha):
        result = self.analyze(sha)
        assert result["recommendation"]["action"] == "deploy", result["recommendation"]
        approval = self.post(
            f"/recommendations/{result['recommendation_id']}/decision",
            {"decision": "approved", "action": "deploy", **self.context(result)},
        )
        started = time.monotonic()
        execution = self.post("/executions", {
            "approval_id": approval["id"], "mode": "github_workflow", "workflow_ref_risk_acknowledged": True,
        })
        return execution, time.monotonic() - started

    def wait_for(self, execution_id, states):
        deadline = time.monotonic() + STATE_LIMIT_SECONDS
        while time.monotonic() < deadline:
            execution = self.get(f"/executions/{execution_id}")
            if execution["state"] in states:
                return execution
            time.sleep(3)
        pytest.fail(f"execution {execution_id} did not reach {sorted(states)}; last state {execution['state']}")

    def deploy_level(self):
        return {item["action"]: item["current_level"] for item in self.get("/capabilities")["capabilities"]}["deploy"]


@contextmanager
def running_app(settings: Settings):
    """The real app with its background threads, as uvicorn would run it."""
    with TestClient(
        create_app(settings), base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        yield Operator(client)


def next_target(live) -> str:
    with sqlite3.connect(live["settings"].database) as db:
        deployed = db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0]
    baseline, target = live["commits"]
    return baseline if deployed == target else target


def audit_count(settings: Settings, event_type: str) -> int:
    with sqlite3.connect(settings.database) as db:
        return db.execute("SELECT COUNT(*) FROM audit_events WHERE type = ?", (event_type,)).fetchone()[0]


def assert_clean(settings: Settings):
    for event_type in (
        "execution_incident", "capability_demoted", "workflow_timed_out", "workflow_gate_rejected",
    ):
        assert audit_count(settings, event_type) == 0, f"unexpected {event_type} in the audit"


def assert_gate_approved(settings: Settings, execution: dict):
    """Feature 006: GitHub records exactly one approval, from this gatekeeper operation."""
    client = GitHubClient(settings.repository, settings.environment, settings.github_token)
    try:
        approvals = client.workflow_run_approvals(execution["github_run_id"])
    finally:
        client.close()
    assert [(item["state"], item["comment"]) for item in approvals] == [
        ("approved", f"gatekeeper operation {execution['id']}"),
    ], approvals
    assert execution["gate_approved_at"] is not None


def test_live_request_returns_running_and_tracker_finishes(live):
    settings = live["settings"]
    with running_app(settings) as op:
        execution, seconds = op.start_deploy(next_target(live))
        # The request must not wait for the run: GitHub takes far longer to queue and run it.
        assert execution["state"] == "running", execution
        assert execution["deadline_at"] - execution["dispatched_at"] == settings.workflow_timeout
        assert seconds < 30, f"POST /executions took {seconds:.1f}s"
        final = op.wait_for(execution["id"], TERMINAL)
        assert final["state"] == "verified_success", final
        assert op.deploy_level() == 4
    assert_clean(settings)
    assert_gate_approved(settings, final)


def test_live_logout_parks_execution_until_confirmed(live):
    settings = live["settings"]
    with running_app(settings) as op:
        execution, _ = op.start_deploy(next_target(live))
        assert execution["state"] == "running", execution
        op.post("/session/logout")
        watcher = Operator(op.client)  # another session; the launching one is gone
        parked = watcher.wait_for(execution["id"], TERMINAL | {"awaiting_confirmation"})
        assert parked["state"] == "awaiting_confirmation", parked
        assert watcher.deploy_level() == 4
        watcher.post(f"/executions/{execution['id']}/confirm")
        final = watcher.wait_for(execution["id"], TERMINAL)
        assert final["state"] == "verified_success", final
    assert audit_count(settings, "execution_confirmed") == 1
    assert_clean(settings)
    assert_gate_approved(settings, final)


def test_live_tracking_resumes_after_restart(live):
    settings = live["settings"]
    with running_app(settings) as op:
        execution, _ = op.start_deploy(next_target(live))
        assert execution["state"] == "running", execution
    # Leaving the context stops the app while the run is still in progress.
    with running_app(settings) as op:
        assert audit_count(settings, "workflow_tracking_resumed") >= 1
        final = op.wait_for(execution["id"], TERMINAL | {"awaiting_confirmation"})
        assert final["state"] == "verified_success", final
    assert_clean(settings)
    assert_gate_approved(settings, final)
