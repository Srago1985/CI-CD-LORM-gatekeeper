"""Demo mode (feature 005): the real app with an in-memory GitHub the presenter controls.

Run with ``python -m gatekeeper.demo``. Nothing here touches the network. The control
panel (``/demo/*``) changes only the simulated outside world; levels, approvals,
executions and the audit log go through the unchanged gatekeeper code.
"""
from __future__ import annotations

import argparse
import hashlib
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from gatekeeper.app import create_app
from gatekeeper.auth import current_operator, require_csrf
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubUnavailable, Observation, Snapshot, WorkflowMismatch

DEMO_REPOSITORY = "demo/training"
DEMO_ENVIRONMENT = "training"
DEMO_OPERATOR = "demo"
DEMO_PASSWORD = "demo-password"
DEMO_CHECK = {"name": "tests", "kind": "check_run", "source_id": 1}
DEMO_WORKFLOW_REF = "refs/tags/training-v1"
WORKFLOW_PATH = ".github/workflows/training-deploy.yml"
DEFAULT_AUTO_COMPLETE_SECONDS = 10
IN_PROGRESS_AFTER_SECONDS = 2
LOG_LIMIT = 50

Outcome = Literal["success", "failure", "bad_artifact"]
OUTCOMES = ("success", "failure", "bad_artifact")
# Feature 006: the next run can be tampered with to show the gate rejecting it.
Tamper = Literal["none", "workflow_sha", "ref"]
DEMO_ENVIRONMENT_ID = 1
GITHUB_WORKFLOW_NAME = "Training deployment simulation"


def demo_sha(name: str) -> str:
    return hashlib.sha1(f"gatekeeper-demo:{name}".encode()).hexdigest()


DEMO_WORKFLOW_SHA = demo_sha("training-workflow")

# name, label, initial status, initial conclusion
DEMO_COMMITS = (
    ("release-1", "Зелёный CI", "completed", "success"),
    ("release-2", "Зелёный CI", "completed", "success"),
    ("release-3", "Зелёный CI", "completed", "success"),
    ("broken", "Упавший тест", "completed", "failure"),
    ("in-progress", "CI ещё выполняется", "in_progress", None),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class DemoWorld:
    """State of the simulated outside world, shared by GitHub calls and the panel."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.github_available = True
        self.auto_complete_seconds = DEFAULT_AUTO_COMPLETE_SECONDS
        self.default_outcome: Outcome = "success"
        self.next_tamper: Tamper = "none"
        self.commits: dict[str, dict[str, Any]] = {}
        for index, (name, label, status, conclusion) in enumerate(DEMO_COMMITS):
            self.commits[name] = {
                "name": name, "sha": demo_sha(name), "label": label, "status": status,
                "conclusion": conclusion, "attempt": 1, "run_id": 100 + index * 10,
            }
        self.runs: dict[int, dict[str, Any]] = {}
        self.next_run_id = 9001
        self.log: list[dict[str, str]] = []

    def _note(self, text: str) -> None:
        self.log.append({"at": _now_iso(), "text": text})
        del self.log[:-LOG_LIMIT]

    def _commit_by_sha(self, sha: str) -> dict[str, Any] | None:
        return next((commit for commit in self.commits.values() if commit["sha"] == sha), None)

    def _require_github(self) -> None:
        if not self.github_available:
            raise GitHubUnavailable("GitHub is unavailable (demo control panel)")

    def _advance_run(self, run: dict[str, Any]) -> None:
        # Like GitHub with the training environment (feature 006): queued, then waiting
        # for the gatekeeper's review; the job runs and completes only after approval.
        if run["status"] == "completed":
            return
        now = self.clock()
        if run["approved_at"] is None:
            if now - run["dispatched_at"] >= IN_PROGRESS_AFTER_SECONDS:
                run["status"] = "waiting"
            return
        age = now - run["approved_at"]
        if self.auto_complete_seconds and age >= self.auto_complete_seconds:
            self._complete(run, self.default_outcome, automatic=True)
        elif age >= IN_PROGRESS_AFTER_SECONDS:
            run["status"] = "in_progress"

    def _complete(self, run: dict[str, Any], outcome: str, *, automatic: bool = False) -> None:
        run["status"] = "completed"
        run["outcome"] = outcome
        how = "автоматически" if automatic else "на пульте"
        self._note(f"Run {run['run_id']} завершён {how}: {OUTCOME_LABELS[outcome]}")

    def _stop_run(self, run: dict[str, Any], outcome: str, text: str) -> None:
        run["status"] = "completed"
        run["outcome"] = outcome
        self._note(text)

    # ----- control panel -----

    def state(self) -> dict[str, Any]:
        with self.lock:
            for run in self.runs.values():
                self._advance_run(run)
            now = self.clock()
            return {
                "github_available": self.github_available,
                "auto_complete_seconds": self.auto_complete_seconds,
                "default_outcome": self.default_outcome,
                "next_tamper": self.next_tamper,
                "commits": [
                    {key: commit[key] for key in ("name", "sha", "label", "status", "conclusion", "attempt")}
                    for commit in self.commits.values()
                ],
                "runs": [
                    {
                        "run_id": run["run_id"], "operation_id": run["operation_id"],
                        "commit_sha": run["commit_sha"], "status": run["status"],
                        "outcome": run["outcome"], "age_seconds": int(now - run["dispatched_at"]),
                        "approved": run["approved_at"] is not None, "tamper": run["tamper"],
                    }
                    for run in sorted(self.runs.values(), key=lambda item: -item["run_id"])
                ],
                "log": list(reversed(self.log)),
            }

    def rerun_ci(self, name: str, result: Literal["success", "failure", "in_progress"]) -> None:
        with self.lock:
            commit = self.commits.get(name)
            if commit is None:
                raise LookupError(name)
            commit["attempt"] += 1
            commit["run_id"] += 1
            commit["status"] = "in_progress" if result == "in_progress" else "completed"
            commit["conclusion"] = None if result == "in_progress" else result
            self._note(f"CI {name} перезапущен (попытка {commit['attempt']}): {CI_LABELS[result]}")

    def set_github(self, available: bool) -> None:
        with self.lock:
            self.github_available = available
            self._note("GitHub доступен" if available else "GitHub недоступен")

    def set_workflow(self, auto_complete_seconds: int, default_outcome: Outcome, next_tamper: Tamper = "none") -> None:
        with self.lock:
            self.auto_complete_seconds = auto_complete_seconds
            self.default_outcome = default_outcome
            self.next_tamper = next_tamper
            mode = f"через {auto_complete_seconds} с после одобрения" if auto_complete_seconds else "выключено"
            self._note(
                f"Автозавершение run: {mode}, исход: {OUTCOME_LABELS[default_outcome]}, "
                f"следующий run: {TAMPER_LABELS[next_tamper]}"
            )

    def complete_run(self, run_id: int, outcome: Outcome) -> None:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None:
                raise LookupError(run_id)
            self._advance_run(run)
            if run["status"] == "completed":
                raise ValueError("Run is already completed")
            if run["approved_at"] is None:
                raise ValueError("Run waits for the gatekeeper approval")
            self._complete(run, outcome)

    # ----- what the gatekeeper sees as GitHub -----

    def observe(self, commit_sha: str, required_checks: tuple[dict[str, Any], ...]) -> Snapshot:
        with self.lock:
            self._require_github()
            commit = self._commit_by_sha(commit_sha)
            observations = []
            for required in required_checks:
                if commit is None or required != DEMO_CHECK:
                    observations.append(Observation(
                        required["name"], required["kind"], required["source_id"], "unknown", None,
                        reason="No matching check run for this commit",
                    ))
                    continue
                observations.append(Observation(
                    required["name"], required["kind"], required["source_id"], commit["status"],
                    commit["conclusion"], run_id=commit["run_id"], attempt=commit["attempt"],
                    suite_id=commit["run_id"] + 5000, check_id=commit["run_id"] + 7000,
                ))
            return Snapshot(
                DEMO_REPOSITORY, commit_sha, DEMO_ENVIRONMENT, required_checks,
                tuple(observations), _now_iso(),
            )

    def verify_release(self, tag: str, workflow_sha: str) -> None:
        with self.lock:
            self._require_github()
            if tag != DEMO_WORKFLOW_REF or workflow_sha != DEMO_WORKFLOW_SHA:
                raise GitHubUnavailable("Release does not point to the trusted workflow commit")

    def verify_workflow(self, workflow: str, workflow_sha: str) -> None:
        with self.lock:
            self._require_github()
            if f".github/workflows/{workflow}" != WORKFLOW_PATH or workflow_sha != DEMO_WORKFLOW_SHA:
                raise GitHubUnavailable("Workflow content does not match the trusted version")

    def dispatch(self, ref: str, commit_sha: str, operation_id: int) -> int:
        with self.lock:
            self._require_github()
            run_id = self.next_run_id
            self.next_run_id += 1
            self.runs[run_id] = {
                "run_id": run_id, "operation_id": operation_id, "commit_sha": commit_sha,
                "ref": ref, "status": "queued", "outcome": None, "dispatched_at": self.clock(),
                "approved_at": None, "reviews": [], "tamper": self.next_tamper,
            }
            tamper = "" if self.next_tamper == "none" else f" (подменён: {TAMPER_LABELS[self.next_tamper]})"
            self.next_tamper = "none"
            self._note(f"Dispatch операции {operation_id}: run {run_id}{tamper}")
            return run_id

    def _run(self, run_id: int) -> dict[str, Any]:
        self._require_github()
        run = self.runs.get(run_id)
        if run is None:
            raise GitHubUnavailable("Workflow run is unknown to the demo world")
        self._advance_run(run)
        return run

    def pending_deployments(self, run_id: int) -> list[dict]:
        with self.lock:
            run = self._run(run_id)
            if run["status"] != "waiting":
                return []
            return [{
                "environment": {"id": DEMO_ENVIRONMENT_ID, "name": DEMO_ENVIRONMENT},
                "current_user_can_approve": True,
            }]

    def review(self, run_id: int, environment_id: int, approve: bool, comment: str) -> None:
        with self.lock:
            run = self._run(run_id)
            if run["status"] != "waiting" or environment_id != DEMO_ENVIRONMENT_ID:
                raise GitHubUnavailable("No deployment is waiting for review")
            run["reviews"].append({
                "state": "approved" if approve else "rejected", "comment": comment,
                "environments": [{"id": DEMO_ENVIRONMENT_ID, "name": DEMO_ENVIRONMENT}],
            })
            if approve:
                run["approved_at"] = self.clock()
                run["status"] = "queued"
                self._note(f"Gatekeeper одобрил run {run_id} в окружении {DEMO_ENVIRONMENT}")
            else:
                self._stop_run(run, "rejected", f"Gatekeeper отклонил run {run_id}: job не выполнялся")

    def approvals(self, run_id: int) -> list[dict]:
        with self.lock:
            return list(self._run(run_id)["reviews"])

    def cancel(self, run_id: int) -> None:
        with self.lock:
            run = self._run(run_id)
            if run["status"] != "completed":
                self._stop_run(run, "cancelled", f"Gatekeeper отменил run {run_id}")

    def workflow_run(self, run_id: int) -> dict:
        with self.lock:
            self._require_github()
            run = self.runs.get(run_id)
            if run is None:
                raise WorkflowMismatch("Workflow run is unknown to the demo world")
            self._advance_run(run)
            completed = run["status"] == "completed"
            return {
                "id": run_id, "event": "workflow_dispatch", "path": WORKFLOW_PATH,
                "name": GITHUB_WORKFLOW_NAME,
                "head_sha": demo_sha("other-workflow") if run["tamper"] == "workflow_sha" else DEMO_WORKFLOW_SHA,
                "head_branch": "training-v0" if run["tamper"] == "ref" else DEMO_WORKFLOW_REF.removeprefix("refs/tags/"),
                "run_attempt": 1,
                "display_title": (
                    f"Training operation {run['operation_id']} commit {run['commit_sha']}"
                    if run["status"] != "queued" or run["approved_at"] is not None else GITHUB_WORKFLOW_NAME
                ),
                "repository": {"full_name": DEMO_REPOSITORY},
                "head_repository": {"full_name": DEMO_REPOSITORY},
                "status": run["status"],
                "conclusion": (
                    ("success" if run["outcome"] in {"success", "bad_artifact"} else "failure") if completed else None
                ),
            }

    def verify_artifact(self, run_id: int, operation_id: int, commit_sha: str) -> None:
        with self.lock:
            self._require_github()
            run = self.runs.get(run_id)
            if (
                run is None or run["status"] != "completed" or run["outcome"] == "bad_artifact"
                or run["operation_id"] != operation_id or run["commit_sha"] != commit_sha
            ):
                raise GitHubUnavailable("Workflow artifact does not match the operation")


OUTCOME_LABELS = {
    "success": "успех", "failure": "провал", "bad_artifact": "подменённый артефакт",
    "rejected": "отклонён gatekeeper", "cancelled": "отменён gatekeeper",
}
TAMPER_LABELS = {"none": "без подмены", "workflow_sha": "чужой SHA workflow", "ref": "другой тег"}
CI_LABELS = {"success": "успех", "failure": "провал", "in_progress": "выполняется"}


class DemoGitHub:
    """GitHubWorkflowObserver backed by DemoWorld."""

    def __init__(self, world: DemoWorld):
        self.world = world

    def observe(self, commit_sha, required_checks):
        return self.world.observe(commit_sha, required_checks)

    def verify_immutable_workflow_release(self, tag, workflow_sha):
        # The app passes the tag name derived from refs/tags/<tag>.
        self.world.verify_release(tag if tag.startswith("refs/") else f"refs/tags/{tag}", workflow_sha)

    def verify_training_workflow(self, workflow, workflow_sha):
        self.world.verify_workflow(workflow, workflow_sha)

    def dispatch(self, workflow, ref, commit_sha, operation_id):
        if f".github/workflows/{workflow}" != WORKFLOW_PATH:
            raise GitHubUnavailable("Unexpected workflow")
        return self.world.dispatch(ref, commit_sha, operation_id)

    def workflow_run(self, run_id):
        return self.world.workflow_run(run_id)

    def verify_workflow_artifact(self, run_id, operation_id, commit_sha):
        self.world.verify_artifact(run_id, operation_id, commit_sha)

    def pending_deployments(self, run_id):
        return self.world.pending_deployments(run_id)

    def review_pending_deployment(self, run_id, environment_id, approve, comment):
        self.world.review(run_id, environment_id, approve, comment)

    def workflow_run_approvals(self, run_id):
        return self.world.approvals(run_id)

    def cancel_workflow_run(self, run_id):
        self.world.cancel(run_id)


def demo_settings(database: Path) -> Settings:
    return Settings(
        database=database, repository=DEMO_REPOSITORY, environment=DEMO_ENVIRONMENT,
        required_checks=(DEMO_CHECK,), github_token="demo-offline-no-token",
        operator_name=DEMO_OPERATOR, operator_password=DEMO_PASSWORD,
        workflow_ref=DEMO_WORKFLOW_REF, workflow_sha=DEMO_WORKFLOW_SHA, workflow_dispatch_enabled=True,
        promotion_min_count=2, promotion_min_period_seconds=30, workflow_poll_seconds=2,
        demo=True,
    )


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RerunRequest(_Strict):
    result: Literal["success", "failure", "in_progress"]


class GitHubRequest(_Strict):
    available: bool


class WorkflowRequest(_Strict):
    auto_complete_seconds: int = Field(ge=0, le=600)
    default_outcome: Outcome
    next_tamper: Tamper = "none"


class CompleteRequest(_Strict):
    outcome: Outcome


def _operator(request: Request, *, write: bool) -> None:
    operator = current_operator(request)
    if write:
        require_csrf(request, operator)


def create_demo_app(
    database: Path, *, world: DemoWorld | None = None, start_background_threads: bool = True,
) -> FastAPI:
    world = world if world is not None else DemoWorld()
    app = create_app(
        demo_settings(database), github=DemoGitHub(world), start_background_threads=start_background_threads,
    )
    app.state.demo_world = world

    # Registered before the SPA catch-all route, so /demo/view still serves the shell.
    @app.get("/demo/state")
    def demo_state(request: Request):
        _operator(request, write=False)
        return world.state()

    @app.post("/demo/commits/{name}/rerun")
    def demo_rerun(name: str, body: RerunRequest, request: Request):
        _operator(request, write=True)
        try:
            world.rerun_ci(name, body.result)
        except LookupError:
            raise HTTPException(status_code=404, detail="Unknown demo commit")
        return world.state()

    @app.post("/demo/github")
    def demo_github(body: GitHubRequest, request: Request):
        _operator(request, write=True)
        world.set_github(body.available)
        return world.state()

    @app.post("/demo/workflow")
    def demo_workflow(body: WorkflowRequest, request: Request):
        _operator(request, write=True)
        world.set_workflow(body.auto_complete_seconds, body.default_outcome, body.next_tamper)
        return world.state()

    @app.post("/demo/runs/{run_id}/complete")
    def demo_complete(run_id: int, body: CompleteRequest, request: Request):
        _operator(request, write=True)
        try:
            world.complete_run(run_id, body.outcome)
        except LookupError:
            raise HTTPException(status_code=404, detail="Unknown demo run")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return world.state()

    # FastAPI matches routes in registration order: move the demo routes ahead of the
    # SPA catch-all that create_app registered last.
    routes = app.router.routes
    demo_routes = [route for route in routes if getattr(route, "path", "").startswith("/demo/")]
    for route in demo_routes:
        routes.remove(route)
    catch_all = next(index for index, route in enumerate(routes) if getattr(route, "path", "") == "/{path:path}")
    routes[catch_all:catch_all] = demo_routes
    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    parser = argparse.ArgumentParser(
        prog="python -m gatekeeper.demo",
        description="Демо-режим: gatekeeper с имитацией GitHub, без сети и токена.",
    )
    parser.add_argument("--port", type=int, default=8000, help="порт на 127.0.0.1 (по умолчанию 8000)")
    parser.add_argument("--db", type=Path, help="файл SQLite; по умолчанию новая временная БД")
    args = parser.parse_args(argv)

    temporary = None
    if args.db is None:
        temporary = tempfile.TemporaryDirectory(prefix="gatekeeper-demo-")
        database = Path(temporary.name) / "demo.sqlite3"
    else:
        database = args.db
    app = create_demo_app(database)
    print("Демо-режим gatekeeper: GitHub имитируется, сеть и токен не нужны.")
    print(f"  Адрес:  http://127.0.0.1:{args.port}")
    print(f"  Вход:   {DEMO_OPERATOR} / {DEMO_PASSWORD}")
    print(f"  БД:     {database}" + (" (временная, удаляется при выходе)" if temporary else ""))
    print("  Пульт «Внешний мир» — в меню после входа. Остановка: Ctrl+C.")
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if temporary is not None:
            temporary.cleanup()


if __name__ == "__main__":
    main()
