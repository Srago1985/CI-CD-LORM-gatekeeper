import sqlite3
import time
from collections.abc import Callable

from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.config import Settings
from gatekeeper.github_client import (
    DispatchUnknown, GitHubObserver, GitHubUnavailable, GitHubWorkflowObserver, WorkflowMismatch,
)
from gatekeeper.storage import DecisionConflict, Storage

STORAGE_FAILURE_AFTER_DISPATCH = "Storage failure after workflow dispatch"
Clock = Callable[[], int]


def system_clock() -> int:
    return int(time.time())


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
        raise WorkflowMismatch("Workflow run does not match the approved training context")
    # GitHub вычисляет run-name асинхронно: пока run в очереди, display_title
    # может оставаться именем workflow по умолчанию. Привязка к операции
    # гарантируется финальной проверкой завершённого run и артефактом.
    if run.get("status") == "completed" and run.get("display_title") != (
        f"Training operation {operation_id} commit {commit_sha}"
    ):
        raise WorkflowMismatch("Workflow run does not match the approved training context")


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


def _record_post_dispatch_incident(
    storage: Storage, execution_id: int, outcome: str, reason: str, *, timed_out: bool = False,
) -> None:
    """Фиксирует инцидент и понижает уровень capability после запуска workflow.

    Если операцию уже перевели в конечное состояние (например, оператор закрыл
    её через review), DecisionConflict подавляется: повторно её не трогаем.
    Сбой самой записи (sqlite3.Error) пробрасывается: операция остаётся
    незавершённой и блокирует новые запуски до ручной проверки.
    """
    try:
        storage.record_incident(execution_id, outcome, (reason.strip() or outcome)[:500], timed_out=timed_out)
    except DecisionConflict:
        pass


def _run_dispatched_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    approval: dict, execution_id: int, actor: str, session_hash: str, clock: Clock,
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
    # Один шаг сразу: если run уже завершён, ответ содержит итог. Иначе операция
    # остаётся running и её доводит WorkflowTracker (feature 004, research R3).
    advance_workflow(storage, github, settings, execution_id, actor, session_hash, clock=clock)


def advance_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    execution_id: int, actor: str | None, session_hash: str | None,
    *, clock: Clock = system_clock, enforce_deadline: bool = True,
) -> None:
    """Продвигает операцию режима workflow, пока ей не нужно ждать GitHub.

    Ничего не ждёт: если run ещё не завершён (или GitHub временно недоступен),
    возвращается и повторяется в следующем цикле трекера. Каждый изменяющий шаг
    выполняет прежние проверки разрешения с сессией actor; если этой сессии уже
    нет, операция переходит в awaiting_confirmation без изменений и понижения.
    enforce_deadline=False используется при подтверждении оператором: срок
    ограничивает ожидание GitHub, а не время до подтверждения.
    """
    while True:
        execution = storage.get_tracked_execution(execution_id)
        if execution is None or execution["state"] not in {"running", "verifying", "sandbox_applied"}:
            return
        state = execution["state"]
        deadline = execution["deadline_at"] if enforce_deadline else None
        if _expired(storage, execution_id, deadline, clock, "Workflow result timed out"):
            return
        if state == "running":
            if not _complete_running(storage, github, settings, execution, actor, session_hash, clock, deadline):
                return
        elif state == "verifying":
            if not _apply_verified(storage, github, settings, execution, actor, session_hash, clock):
                return
        else:
            _verify_applied(storage, github, settings, execution, actor, session_hash, clock)
            return


def _expired(storage: Storage, execution_id: int, deadline: int | None, clock: Clock, reason: str) -> bool:
    if deadline is None or clock() <= deadline:
        return False
    _record_post_dispatch_incident(storage, execution_id, "unverifiable", reason, timed_out=True)
    return True


def _moved_on(storage: Storage, execution: dict) -> bool:
    """Another worker (request, tracker or confirmation) already advanced this step.

    A refused transition is then a lost race, not a failure: the winner owns the
    operation, so no incident is recorded (research R8).
    """
    current = storage.get_tracked_execution(execution["id"])
    return current is not None and current["state"] != execution["state"]


def _session_or_park(
    storage: Storage, execution: dict, actor: str | None, session_hash: str | None, clock: Clock,
) -> bool:
    if storage.session_active(actor, session_hash, clock()):
        return True
    storage.await_confirmation(execution["id"], execution["state"])
    return False


def _complete_running(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings, execution: dict,
    actor: str | None, session_hash: str | None, clock: Clock, deadline: int | None,
) -> bool:
    execution_id, run_id, commit_sha = execution["id"], execution["github_run_id"], execution["commit_sha"]
    try:
        run = github.workflow_run(run_id)
        _validate_workflow_run(run, run_id, execution_id, commit_sha, settings)
    except WorkflowMismatch as exc:
        _record_post_dispatch_incident(storage, execution_id, "unverifiable", str(exc))
        return False
    except GitHubUnavailable:
        return False  # временный сбой чтения: повторить до срока (FR-005)
    if run.get("status") != "completed":
        if run.get("status") not in {"queued", "in_progress", "requested", "waiting", "pending"}:
            _record_post_dispatch_incident(storage, execution_id, "unverifiable", "Workflow status is invalid")
        return False
    if run.get("conclusion") != "success":
        _record_post_dispatch_incident(storage, execution_id, "failed", "Training workflow did not succeed")
        return False
    try:
        github.verify_workflow_artifact(run_id, execution_id, commit_sha)
        if _expired(storage, execution_id, deadline, clock, "Workflow verification timed out"):
            return False
        final = github.workflow_run(run_id)
        _validate_workflow_run(final, run_id, execution_id, commit_sha, settings)
        if final.get("status") != "completed" or final.get("conclusion") != "success":
            raise GitHubUnavailable("Workflow result changed during verification")
        snapshot = github.observe(commit_sha, settings.required_checks)
        if not _session_or_park(storage, execution, actor, session_hash, clock):
            return False
        storage.mark_workflow_verified(execution_id, actor, session_hash, snapshot)
    except GitHubUnavailable as exc:
        _record_post_dispatch_incident(storage, execution_id, "unverifiable", str(exc))
        return False
    except (AuthorizationDenied, LookupError, DecisionConflict) as exc:
        if not _moved_on(storage, execution):
            _record_post_dispatch_incident(storage, execution_id, "incident", str(exc))
        return False
    except sqlite3.Error:
        _record_post_dispatch_incident(storage, execution_id, "incident", STORAGE_FAILURE_AFTER_DISPATCH)
        return False
    return True


def _apply_verified(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings, execution: dict,
    actor: str | None, session_hash: str | None, clock: Clock,
) -> bool:
    execution_id, commit_sha = execution["id"], execution["commit_sha"]
    try:
        if not _session_or_park(storage, execution, actor, session_hash, clock):
            return False
        revision = storage.get_sandbox_revision(execution["environment"])
        snapshot = github.observe(commit_sha, settings.required_checks)
        storage.apply_workflow_sandbox(execution_id, actor, session_hash, snapshot, revision)
    except GitHubUnavailable as exc:
        _record_post_dispatch_incident(storage, execution_id, "unverifiable", str(exc))
        return False
    except (AuthorizationDenied, LookupError, DecisionConflict) as exc:
        if not _moved_on(storage, execution):
            _record_post_dispatch_incident(storage, execution_id, "incident", str(exc))
        return False
    except sqlite3.Error:
        _record_post_dispatch_incident(storage, execution_id, "incident", STORAGE_FAILURE_AFTER_DISPATCH)
        return False
    return True


def _verify_applied(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings, execution: dict,
    actor: str | None, session_hash: str | None, clock: Clock,
) -> None:
    execution_id = execution["id"]
    try:
        snapshot = github.observe(execution["commit_sha"], settings.required_checks)
    except GitHubUnavailable:
        _record_post_dispatch_incident(
            storage, execution_id, "unverifiable", "CI data unavailable after local action",
        )
        return
    if not _session_or_park(storage, execution, actor, session_hash, clock):
        return
    try:
        storage.verify_local_sandbox(execution_id, actor, session_hash, snapshot, execution["sandbox_revision"])
    except (DecisionConflict, ValueError) as exc:
        if not _moved_on(storage, execution):
            _record_post_dispatch_incident(storage, execution_id, "incident", str(exc))
    except sqlite3.Error:
        _record_post_dispatch_incident(storage, execution_id, "incident", STORAGE_FAILURE_AFTER_DISPATCH)


def confirm_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    execution_id: int, actor: str, session_hash: str,
) -> dict:
    """Оператор подтверждает операцию в awaiting_confirmation (feature 004, R7)."""
    storage.confirm_execution(execution_id, actor, session_hash)
    advance_workflow(storage, github, settings, execution_id, actor, session_hash, enforce_deadline=False)
    execution = storage.get_execution(execution_id)
    if execution is None:
        raise RuntimeError("Execution disappeared after confirmation")
    return execution


def execute_workflow(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
    approval_id: int, actor: str, session_hash: str, *, clock: Clock = system_clock,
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
        storage.begin_dispatch(
            execution_id, actor, session_hash, snapshot, timeout=settings.workflow_timeout, now=clock(),
        )
    except GitHubUnavailable:
        storage.block_reserved_execution(execution_id, "CI data unavailable before workflow dispatch")
    except AuthorizationDenied as exc:
        storage.block_reserved_execution(execution_id, str(exc))
    else:
        _run_dispatched_workflow(storage, github, settings, approval, execution_id, actor, session_hash, clock)
    execution = storage.get_execution(execution_id)
    if execution is None:
        raise RuntimeError("Execution disappeared after workflow processing")
    return execution
