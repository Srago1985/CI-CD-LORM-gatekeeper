import sqlite3
import time

from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.config import Settings
from gatekeeper.github_client import DispatchUnknown, GitHubObserver, GitHubUnavailable, GitHubWorkflowObserver
from gatekeeper.storage import DecisionConflict, Storage

STORAGE_FAILURE_AFTER_DISPATCH = "Storage failure after workflow dispatch"


class WorkflowFailed(RuntimeError):
    pass


def _validate_workflow_run(
    run: dict, run_id: int, operation_id: int, commit_sha: str, settings: Settings,
) -> None:
    repository = run.get("repository")
    head_repository = run.get("head_repository")
    if (
        type(run.get("id")) is not int or run.get("id") != run_id or run.get("event") != "workflow_dispatch"
        or run.get("path") != ".github/workflows/training-deploy.yml"
        or run.get("head_sha") != settings.workflow_sha
        or type(run.get("run_attempt")) is not int or run.get("run_attempt") != 1
        or not isinstance(repository, dict) or repository.get("full_name") != settings.repository
        or not isinstance(head_repository, dict) or head_repository.get("full_name") != settings.repository
    ):
        raise GitHubUnavailable("Workflow run does not match the approved training context")
    # GitHub вычисляет run-name асинхронно: пока run в очереди, display_title
    # может оставаться именем workflow по умолчанию. Привязка к операции
    # гарантируется финальной проверкой завершённого run и артефактом.
    if run.get("status") == "completed" and run.get("display_title") != (
        f"Training operation {operation_id} commit {commit_sha}"
    ):
        raise GitHubUnavailable("Workflow run does not match the approved training context")


def _wait_for_workflow(
    github: GitHubWorkflowObserver, settings: Settings, run_id: int, operation_id: int, commit_sha: str,
) -> None:
    deadline = time.monotonic() + settings.workflow_timeout
    while True:
        run = github.workflow_run(run_id)
        _validate_workflow_run(run, run_id, operation_id, commit_sha, settings)
        if run.get("status") == "completed":
            if run.get("conclusion") != "success":
                raise WorkflowFailed("Training workflow did not succeed")
            break
        if run.get("status") not in {"queued", "in_progress", "requested", "waiting", "pending"}:
            raise GitHubUnavailable("Workflow status is invalid")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GitHubUnavailable("Workflow result timed out")
        time.sleep(min(2, remaining))
    github.verify_workflow_artifact(run_id, operation_id, commit_sha)
    if time.monotonic() > deadline:
        raise GitHubUnavailable("Workflow verification timed out")
    final = github.workflow_run(run_id)
    _validate_workflow_run(final, run_id, operation_id, commit_sha, settings)
    if final.get("status") != "completed" or final.get("conclusion") != "success":
        raise GitHubUnavailable("Workflow result changed during verification")
    if time.monotonic() > deadline:
        raise GitHubUnavailable("Workflow verification timed out")


def execute_local(
    storage: Storage, github: GitHubObserver, settings: Settings,
    approval_id: int, actor: str, session_hash: str,
) -> dict:
    approval = storage.get_approval_context(approval_id)
    if approval is None:
        raise AuthorizationDenied("Approval not found")
    snapshot = github.observe(approval["commit_sha"], settings.required_checks)
    execution_id = storage.reserve_execution(approval_id, actor, session_hash, snapshot, require_baseline=True)
    try:
        revision = storage.get_sandbox_revision(approval["environment"])
        snapshot = github.observe(approval["commit_sha"], settings.required_checks)
        storage.apply_local_sandbox(execution_id, actor, session_hash, snapshot, revision)
    except GitHubUnavailable:
        storage.block_reserved_execution(execution_id, "CI data unavailable before local action")
    except (AuthorizationDenied, LookupError) as exc:
        storage.block_reserved_execution(execution_id, str(exc))
    else:
        try:
            snapshot = github.observe(approval["commit_sha"], settings.required_checks)
        except GitHubUnavailable:
            storage.record_incident(execution_id, "unverifiable", "CI data unavailable after local action")
        else:
            storage.verify_local_sandbox(execution_id, actor, session_hash, snapshot, revision + 1)
    execution = storage.get_execution(execution_id)
    if execution is None:
        raise RuntimeError("Execution disappeared after local processing")
    return execution


def _record_post_dispatch_incident(storage: Storage, execution_id: int, outcome: str, reason: str) -> None:
    """Фиксирует инцидент и понижает уровень capability после запуска workflow.

    Если операцию уже перевели в конечное состояние (например, оператор закрыл
    её через review), DecisionConflict подавляется: повторно её не трогаем.
    Сбой самой записи (sqlite3.Error) пробрасывается: операция остаётся
    незавершённой и блокирует новые запуски до ручной проверки.
    """
    try:
        storage.record_incident(execution_id, outcome, (reason.strip() or outcome)[:500])
    except DecisionConflict:
        pass


def _run_dispatched_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    approval: dict, execution_id: int, actor: str, session_hash: str,
) -> None:
    # Операция уже в состоянии dispatching: любой сбой с этого момента должен
    # завершаться инцидентом с понижением уровня, а не оставлять её висеть.
    commit_sha = approval["commit_sha"]
    try:
        run_id = github.dispatch("training-deploy.yml", settings.workflow_ref, commit_sha, execution_id)
    except DispatchUnknown:
        _record_post_dispatch_incident(
            storage, execution_id, "dispatch_unknown", "Workflow dispatch result is unknown",
        )
        return
    try:
        storage.record_dispatch_run(execution_id, run_id)
    except (AuthorizationDenied, ValueError, sqlite3.Error) as exc:
        detail = STORAGE_FAILURE_AFTER_DISPATCH if isinstance(exc, sqlite3.Error) else str(exc)
        _record_post_dispatch_incident(
            storage, execution_id, "incident",
            f"Workflow run {run_id!r} was dispatched but could not be recorded: {detail}",
        )
        return
    try:
        _wait_for_workflow(github, settings, run_id, execution_id, commit_sha)
        snapshot = github.observe(commit_sha, settings.required_checks)
        storage.mark_workflow_verified(execution_id, actor, session_hash, snapshot)
        revision = storage.get_sandbox_revision(approval["environment"])
        snapshot = github.observe(commit_sha, settings.required_checks)
        storage.apply_workflow_sandbox(execution_id, actor, session_hash, snapshot, revision)
    except WorkflowFailed as exc:
        _record_post_dispatch_incident(storage, execution_id, "failed", str(exc))
        return
    except GitHubUnavailable as exc:
        _record_post_dispatch_incident(storage, execution_id, "unverifiable", str(exc))
        return
    except (AuthorizationDenied, LookupError, DecisionConflict) as exc:
        _record_post_dispatch_incident(storage, execution_id, "incident", str(exc))
        return
    except sqlite3.Error:
        _record_post_dispatch_incident(storage, execution_id, "incident", STORAGE_FAILURE_AFTER_DISPATCH)
        return
    try:
        snapshot = github.observe(commit_sha, settings.required_checks)
    except GitHubUnavailable:
        _record_post_dispatch_incident(
            storage, execution_id, "unverifiable", "CI data unavailable after local action",
        )
        return
    try:
        storage.verify_local_sandbox(execution_id, actor, session_hash, snapshot, revision + 1)
    except DecisionConflict as exc:
        _record_post_dispatch_incident(storage, execution_id, "incident", str(exc))
    except sqlite3.Error:
        _record_post_dispatch_incident(storage, execution_id, "incident", STORAGE_FAILURE_AFTER_DISPATCH)


def execute_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    approval_id: int, actor: str, session_hash: str,
) -> dict:
    approval = storage.get_approval_context(approval_id)
    if approval is None:
        raise AuthorizationDenied("Approval not found")
    if approval["action"] != "deploy":
        raise AuthorizationDenied("GitHub workflow mode is available only for deployment")
    if not settings.workflow_dispatch_enabled or settings.workflow_ref is None or settings.workflow_sha is None:
        raise AuthorizationDenied("GitHub workflow dispatch is not enabled")
    github.verify_immutable_workflow_release(settings.workflow_ref.removeprefix("refs/tags/"), settings.workflow_sha)
    github.verify_training_workflow("training-deploy.yml", settings.workflow_sha)
    snapshot = github.observe(approval["commit_sha"], settings.required_checks)
    execution_id = storage.reserve_execution(approval_id, actor, session_hash, snapshot, require_baseline=True)
    try:
        snapshot = github.observe(approval["commit_sha"], settings.required_checks)
        storage.begin_dispatch(execution_id, actor, session_hash, snapshot)
    except GitHubUnavailable:
        storage.block_reserved_execution(execution_id, "CI data unavailable before workflow dispatch")
    except AuthorizationDenied as exc:
        storage.block_reserved_execution(execution_id, str(exc))
    else:
        _run_dispatched_workflow(storage, github, settings, approval, execution_id, actor, session_hash)
    execution = storage.get_execution(execution_id)
    if execution is None:
        raise RuntimeError("Execution disappeared after workflow processing")
    return execution
