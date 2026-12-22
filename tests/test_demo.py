"""Feature 005: demo mode with a simulated GitHub (spec US1–US4)."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from gatekeeper.app import create_app
from gatekeeper.demo import (
    DEMO_OPERATOR, DEMO_PASSWORD, DemoWorld, create_demo_app, demo_sha, main,
)
from tests.test_analysis_api import FakeGitHub
from tests.test_approval_api import decision_body
from tests.test_auth_storage import settings  # noqa: F401 — fixture
from tests.test_execution import baseline_body

RELEASE_1, RELEASE_2 = demo_sha("release-1"), demo_sha("release-2")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def demo(tmp_path):
    clock = Clock()
    world = DemoWorld(clock=clock)
    app = create_demo_app(tmp_path / "demo.sqlite3", world=world, start_background_threads=False)
    with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
        login = client.post("/session", json={"name": DEMO_OPERATOR, "password": DEMO_PASSWORD})
        assert login.status_code == 200
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        yield client, headers, world, clock, tmp_path / "demo.sqlite3"


def analyze(client, headers, sha, action="deploy"):
    response = client.post(
        "/analyses", headers=headers, json={"commit_sha": sha, "environment": "training", "action": action},
    )
    assert response.status_code == 200, response.text
    return response.json()


def deploy_level(database):
    with sqlite3.connect(database) as db:
        return db.execute("SELECT current_level FROM capabilities WHERE action = 'deploy'").fetchone()[0]


def promote_deploy(client, headers, database):
    """Baseline on release-1, two reviewed recommendations, promotion by the human operator.

    Timestamps are moved back instead of waiting the demo's 30 s history period.
    """
    baseline = analyze(client, headers, RELEASE_1)
    assert client.post("/sandbox/initialize", headers=headers, json=baseline_body(baseline)).status_code == 200
    ids = [analyze(client, headers, RELEASE_2)["recommendation_id"] for _ in range(2)]
    now = datetime.now(timezone.utc)
    with sqlite3.connect(database) as db:
        db.execute(
            "UPDATE capabilities SET downgraded_at = ? WHERE action = 'deploy'",
            ((now - timedelta(seconds=120)).isoformat(),),
        )
        for recommendation_id, age in zip(ids, (90, 45)):
            db.execute(
                "UPDATE audit_events SET timestamp = ? WHERE type = 'analysis_created' AND action_id = ?",
                ((now - timedelta(seconds=age)).isoformat(), str(recommendation_id)),
            )
    response = client.post("/capabilities/deploy/promotion", headers=headers, json={
        "reviewed_ids": ids, "reason": "Demo: human reviewed the history",
        "confirmations": {"diagnoses": True, "risks": True, "approval": True, "bounds": True, "rollback": True},
    })
    assert response.status_code == 200, response.text
    assert deploy_level(database) == 4


def approve(client, headers, sha=RELEASE_2):
    result = analyze(client, headers, sha)
    response = client.post(
        f"/recommendations/{result['recommendation_id']}/decision", headers=headers, json=decision_body(result),
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


def start_workflow(client, headers, approval):
    response = client.post("/executions", headers=headers, json={
        "approval_id": approval, "mode": "github_workflow", "workflow_ref_risk_acknowledged": True,
    })
    assert response.status_code == 200, response.text
    return response.json()


def finish(client, execution_id):
    client.app.state.workflow_tracker.tick()
    return client.get(f"/executions/{execution_id}").json()


def pass_gate(client, headers, clock, execution):
    """Feature 006: the run waits at the environment, the gatekeeper approves it."""
    clock.now += 3
    assert finish(client, execution["id"])["state"] == "running"
    run = client.get("/demo/state").json()["runs"][0]
    assert run["approved"] is True
    return run


def panel(client, headers, path, body):
    response = client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def manual_runs(client, headers):
    panel(client, headers, "/demo/workflow", {"auto_complete_seconds": 0, "default_outcome": "success"})


# ----- US1: one command, no network -----

def test_demo_app_needs_no_environment_and_reports_demo(demo, monkeypatch):
    client, headers, world, _, _ = demo
    assert client.get("/ui-context").json() == {
        "repository": "demo/training", "environment": "training",
        "workflow_dispatch_enabled": True, "demo": True,
    }
    state = client.get("/demo/state").json()
    assert [commit["name"] for commit in state["commits"]] == [
        "release-1", "release-2", "release-3", "broken", "in-progress",
    ]
    assert state["github_available"] is True


def test_regular_app_has_no_demo_routes(settings):  # noqa: F811
    with TestClient(
        create_app(settings, github=FakeGitHub()), base_url="http://localhost", client=("127.0.0.1", 50000),
    ) as client:
        assert client.get("/ui-context").json()["demo"] is False
        login = client.post("/session", json={"name": "operator", "password": "a-test-only-password"})
        headers = {"X-CSRF-Token": login.json()["csrf_token"]}
        response = client.post("/demo/github", headers=headers, json={"available": False})
        assert response.status_code in (404, 405)
        # GET falls through to the SPA shell, not to demo state.
        assert client.get("/demo/state").headers["content-type"].startswith("text/html")


def test_demo_commits_give_expected_recommendations(demo):
    client, headers, *_ = demo
    assert analyze(client, headers, RELEASE_1)["recommendation"]["action"] == "deploy"
    broken = analyze(client, headers, demo_sha("broken"))
    assert broken["recommendation"]["action"] == "delay"
    assert broken["snapshot"]["observations"][0]["conclusion"] == "failure"
    assert analyze(client, headers, demo_sha("in-progress"))["recommendation"]["action"] == "delay"
    assert analyze(client, headers, "f" * 40)["recommendation"]["action"] == "delay"


def test_demo_panel_requires_session_and_csrf(demo):
    client, headers, *_ = demo
    assert client.post("/demo/github", json={"available": False}).status_code == 403
    client.post("/session/logout", headers=headers)
    assert client.get("/demo/state").status_code == 401
    assert client.post("/demo/github", headers=headers, json={"available": False}).status_code == 401


def test_main_uses_loopback_and_prints_credentials(monkeypatch, capsys, tmp_path):
    calls = {}
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.update(kwargs))
    main(["--port", "8123", "--db", str(tmp_path / "x.sqlite3")])
    assert calls["host"] == "127.0.0.1" and calls["port"] == 8123
    out = capsys.readouterr().out
    assert DEMO_OPERATOR in out and DEMO_PASSWORD in out and "127.0.0.1:8123" in out


# ----- US2: ladder and automatic demotion -----

def test_successful_workflow_deploy(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    assert execution["state"] == "running"
    run_id = execution["github_run_id"]
    pass_gate(client, headers, clock, execution)
    panel(client, headers, f"/demo/runs/{run_id}/complete", {"outcome": "success"})
    assert finish(client, execution["id"])["state"] == "verified_success"
    assert deploy_level(database) == 4
    assert world.approvals(run_id)[0]["comment"] == f"gatekeeper operation {execution['id']}"


@pytest.mark.parametrize(("outcome", "state"), [("failure", "failed"), ("bad_artifact", "unverifiable")])
def test_failed_run_demotes_deploy(demo, outcome, state):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    pass_gate(client, headers, clock, execution)
    panel(client, headers, f"/demo/runs/{execution['github_run_id']}/complete", {"outcome": outcome})
    assert finish(client, execution["id"])["state"] == state
    assert deploy_level(database) == 3
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == RELEASE_1


def test_ci_rerun_during_run_is_incident_and_demotes(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    pass_gate(client, headers, clock, execution)
    panel(client, headers, "/demo/commits/release-2/rerun", {"result": "success"})
    panel(client, headers, f"/demo/runs/{execution['github_run_id']}/complete", {"outcome": "success"})
    assert finish(client, execution["id"])["state"] == "incident"
    assert deploy_level(database) == 3


def test_ci_rerun_before_the_gate_rejects_the_run_without_demotion(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    panel(client, headers, "/demo/commits/release-2/rerun", {"result": "success"})
    clock.now += 3
    result = finish(client, execution["id"])
    assert result["state"] == "blocked"
    assert deploy_level(database) == 4
    run = client.get("/demo/state").json()["runs"][0]
    assert (run["status"], run["outcome"], run["approved"]) == ("completed", "rejected", False)


@pytest.mark.parametrize("tamper", ["workflow_sha", "ref"])
def test_tampered_run_is_rejected_at_the_gate(demo, tamper):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    panel(client, headers, "/demo/workflow", {
        "auto_complete_seconds": 0, "default_outcome": "success", "next_tamper": tamper,
    })
    execution = start_workflow(client, headers, approve(client, headers))
    assert client.get("/demo/state").json()["next_tamper"] == "none"  # only the next run is tampered
    clock.now += 3
    assert finish(client, execution["id"])["state"] == "blocked"
    assert deploy_level(database) == 4
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT deployed_sha FROM sandbox").fetchone()[0] == RELEASE_1
    # The mismatch is visible while the run is still queued, so the gatekeeper cancels it.
    assert client.get("/demo/state").json()["runs"][0]["outcome"] == "cancelled"


def test_ci_rerun_before_execution_is_refused_without_demotion(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    approval = approve(client, headers)
    panel(client, headers, "/demo/commits/release-2/rerun", {"result": "success"})
    response = client.post("/executions", headers=headers, json={
        "approval_id": approval, "mode": "github_workflow", "workflow_ref_risk_acknowledged": True,
    })
    # The approval was for another CI snapshot: refused before any dispatch.
    assert response.status_code == 409, response.text
    assert deploy_level(database) == 4
    assert world.runs == {}


def test_panel_does_not_touch_gatekeeper_state(demo):
    client, headers, world, clock, database = demo
    with sqlite3.connect(database) as db:
        before = db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0]
    panel(client, headers, "/demo/commits/broken/rerun", {"result": "success"})
    panel(client, headers, "/demo/github", {"available": False})
    panel(client, headers, "/demo/github", {"available": True})
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT COUNT(*) FROM audit_events").fetchone()[0] == before
    state = client.get("/demo/state").json()
    assert state["commits"][3]["conclusion"] == "success" and state["commits"][3]["attempt"] == 2
    assert len(state["log"]) == 3


def test_approval_given_before_promotion_stays_unusable(demo):
    """The page warns by comparing the approval's capability version with the current one."""
    client, headers, world, clock, database = demo
    early = analyze(client, headers, RELEASE_2)
    path = f"/recommendations/{early['recommendation_id']}/decision"
    assert client.post(path, headers=headers, json=decision_body(early)).status_code == 200
    promote_deploy(client, headers, database)
    decision = client.get(path).json()
    deploy = next(
        item for item in client.get("/capabilities").json()["capabilities"] if item["action"] == "deploy"
    )
    assert deploy["current_level"] == 4
    assert decision["capability_version"] < deploy["version"]
    response = client.post("/executions", headers=headers, json={
        "approval_id": decision["id"], "mode": "github_workflow", "workflow_ref_risk_acknowledged": True,
    })
    assert response.status_code == 409
    assert world.runs == {}


# ----- US3: blindness -----

def test_unavailable_github_gives_unknown_and_delay(demo):
    client, headers, *_ = demo
    panel(client, headers, "/demo/github", {"available": False})
    result = analyze(client, headers, RELEASE_1)
    assert result["recommendation"]["action"] == "delay"
    assert result["snapshot"]["observations"][0]["status"] == "unknown"


def test_run_waits_while_github_is_unavailable(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    pass_gate(client, headers, clock, execution)
    panel(client, headers, f"/demo/runs/{execution['github_run_id']}/complete", {"outcome": "success"})
    panel(client, headers, "/demo/github", {"available": False})
    for _ in range(3):
        assert finish(client, execution["id"])["state"] == "running"
    panel(client, headers, "/demo/github", {"available": True})
    assert finish(client, execution["id"])["state"] == "verified_success"
    assert deploy_level(database) == 4


# ----- US4: run control -----

def test_auto_complete_after_configured_seconds(demo):
    client, headers, world, clock, database = demo
    promote_deploy(client, headers, database)
    panel(client, headers, "/demo/workflow", {"auto_complete_seconds": 10, "default_outcome": "success"})
    execution = start_workflow(client, headers, approve(client, headers))
    pass_gate(client, headers, clock, execution)  # the timer starts at the gatekeeper's approval
    clock.now += 3
    assert finish(client, execution["id"])["state"] == "running"
    assert client.get("/demo/state").json()["runs"][0]["status"] == "in_progress"
    clock.now += 10
    assert finish(client, execution["id"])["state"] == "verified_success"


def test_complete_run_errors(demo):
    client, headers, world, clock, database = demo
    assert client.post("/demo/runs/1/complete", headers=headers, json={"outcome": "success"}).status_code == 404
    assert client.post(
        "/demo/commits/nope/rerun", headers=headers, json={"result": "success"},
    ).status_code == 404
    promote_deploy(client, headers, database)
    manual_runs(client, headers)
    execution = start_workflow(client, headers, approve(client, headers))
    run_id = execution["github_run_id"]
    response = client.post(f"/demo/runs/{run_id}/complete", headers=headers, json={"outcome": "success"})
    assert response.status_code == 409 and "gatekeeper" in response.json()["detail"]
    pass_gate(client, headers, clock, execution)
    panel(client, headers, f"/demo/runs/{run_id}/complete", {"outcome": "failure"})
    response = client.post(f"/demo/runs/{run_id}/complete", headers=headers, json={"outcome": "success"})
    assert response.status_code == 409
    assert client.post(
        "/demo/workflow", headers=headers, json={"auto_complete_seconds": 601, "default_outcome": "success"},
    ).status_code == 422
