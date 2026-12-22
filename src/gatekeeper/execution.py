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
# Run statuses before the job starts. With the training environment (feature 006)
# the run waits in `waiting` until the gatekeeper approves the deployment.
PRE_GATE_STATUSES = {"queued", "requested", "pending", "waiting"}


def gate_comment(operation_id: int) -> str:
    return f"gatekeeper operation {operation_id}"


def _expected_title(operation_id: int, commit_sha: str) -> str:
    return f"Training operation {operation_id} commit {commit_sha}"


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
        or settings.workflow_ref is None
        or run.get("head_branch") != settings.workflow_ref.removeprefix("refs/tags/")
        or type(run.get("run_attempt")) is not int or run.get("run_attempt") != 1
        or not isinstance(repository, dict) or repository.get("full_name") != settings.repository
        or not isinstance(head_repository, dict) or head_repository.get("full_name") != settings.repository
    ):
        raise WorkflowMismatch("Workflow run does not match the approved training context")
    # GitHub вычисляет run-name асинхронно: пока run в очереди, display_title
    # может оставаться именем workflow по умолчанию. Привязка к операции
    # гарантируется финальной проверкой завершённого run и артефактом.
    if run.get("status") == "completed" and run.get("display_title") != _expected_title(operation_id, commit_sha):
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
        if (
            state == "running" and execution["gate_approved_at"] is None
            and deadline is not None and clock() > deadline
        ):
            # Nothing ran yet: the gate never approved the run (feature 006, FR-006).
            _reject_gate(storage, github, execution, "Workflow gate timed out before approval")
            return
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
    gate_approved = execution["gate_approved_at"] is not None
    try:
        run = github.workflow_run(run_id)
    except GitHubUnavailable:
        return False  # временный сбой чтения: повторить до срока (FR-005 фичи 004)
    status = run.get("status")
    try:
        _validate_workflow_run(run, run_id, execution_id, commit_sha, settings)
    except WorkflowMismatch as exc:
        if not gate_approved and status in PRE_GATE_STATUSES:
            _reject_gate(storage, github, execution, str(exc))  # ничего не выполнилось (006, R4)
        else:
            _record_post_dispatch_incident(storage, execution_id, "unverifiable", str(exc))
        return False
    if status in PRE_GATE_STATUSES:
        if status == "waiting":
            # После первого одобрения сразу перечитать run: job мог уже стартовать.
            # Повторное одобрение (gate уже записан) цикл не продолжает.
            return _review_gate(storage, github, settings, execution, run, actor, session_hash, clock) and (
                not gate_approved
            )
        return False
    if not gate_approved:
        # Job выполняется или выполнился, а gatekeeper его не одобрял (006, US3).
        _record_post_dispatch_incident(
            storage, execution_id, "incident", "Workflow run started without gatekeeper approval",
        )
        return False
    if status != "completed":
        if status != "in_progress":
            _record_post_dispatch_incident(storage, execution_id, "unverifiable", "Workflow status is invalid")
        return False
    if run.get("conclusion") != "success":
        _record_post_dispatch_incident(storage, execution_id, "failed", "Training workflow did not succeed")
        return False
    try:
        _verify_gate_approvals(github, settings, run_id, execution_id)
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


def _verify_gate_approvals(
    github: GitHubWorkflowObserver, settings: Settings, run_id: int, execution_id: int,
) -> None:
    """The completed run was approved exactly once, by this gatekeeper operation (006, R3)."""
    approvals = github.workflow_run_approvals(run_id)
    if len(approvals) != 1:
        raise GitHubUnavailable("Workflow run approvals do not match the gatekeeper decision")
    approval = approvals[0]
    environments = approval.get("environments")
    if (
        approval.get("state") != "approved" or approval.get("comment") != gate_comment(execution_id)
        or not isinstance(environments, list) or len(environments) != 1
        or not isinstance(environments[0], dict) or environments[0].get("name") != settings.environment
    ):
        raise GitHubUnavailable("Workflow run approvals do not match the gatekeeper decision")


def _reject_gate(storage: Storage, github: GitHubWorkflowObserver, execution: dict, reason: str) -> None:
    """Stop the paused run without running it: reject its deployments or cancel it (006, R4).

    A failed GitHub call does not prevent blocking: without the gatekeeper's
    approval the job never starts.
    """
    execution_id, run_id = execution["id"], execution["github_run_id"]
    rejected = False
    try:
        for deployment in github.pending_deployments(run_id):
            environment = deployment.get("environment")
            environment_id = environment.get("id") if isinstance(environment, dict) else None
            if type(environment_id) is int and environment_id > 0 and deployment.get("current_user_can_approve") is True:
                github.review_pending_deployment(run_id, environment_id, False, gate_comment(execution_id))
                rejected = True
        if not rejected:
            github.cancel_workflow_run(run_id)
    except GitHubUnavailable:
        pass
    try:
        storage.reject_workflow_gate(execution_id, (reason.strip() or "Workflow gate rejected")[:500])
    except DecisionConflict:
        pass


def _review_gate(
    storage: Storage, github: GitHubWorkflowObserver, settings: Settings, execution: dict, run: dict,
    actor: str | None, session_hash: str | None, clock: Clock,
) -> bool:
    """The run waits at the training environment: approve it only if it is this operation (006, US1).

    Returns True when the approval reached GitHub.
    """
    execution_id, run_id, commit_sha = execution["id"], execution["github_run_id"], execution["commit_sha"]
    title = run.get("display_title")
    if title != _expected_title(execution_id, commit_sha):
        if title != run.get("name"):  # имя по умолчанию: run-name ещё не вычислен, ждать
            _reject_gate(storage, github, execution, "Workflow run name does not match the operation")
        return False
    try:
        pending = github.pending_deployments(run_id)
    except GitHubUnavailable:
        return False
    if not pending:
        return False  # GitHub ещё не зарегистрировал ожидающее развёртывание
    environment = pending[0].get("environment") if len(pending) == 1 else None
    environment_id = environment.get("id") if isinstance(environment, dict) else None
    if (
        not isinstance(environment, dict) or environment.get("name") != settings.environment
        or type(environment_id) is not int or environment_id <= 0
    ):
        _reject_gate(storage, github, execution, "Workflow run waits for an unexpected deployment")
        return False
    if execution["gate_approved_at"] is not None:
        # Gate already approved here. GitHub may keep the run waiting for a moment
        # after our approval: never reject it now, and do not approve it twice.
        try:
            approvals = github.workflow_run_approvals(run_id)
        except GitHubUnavailable:
            return False
        if any(
            item.get("state") == "approved" and item.get("comment") == gate_comment(execution_id)
            for item in approvals if isinstance(item, dict)
        ):
            return False  # одобрение уже в GitHub: ждать старта job
        if pending[0].get("current_user_can_approve") is not True:
            return False  # ждать; срок ограничивает ожидание
    elif pending[0].get("current_user_can_approve") is not True:
        _reject_gate(storage, github, execution, "Gatekeeper token cannot approve the training environment")
        return False
    try:
        snapshot = github.observe(commit_sha, settings.required_checks)
    except GitHubUnavailable:
        return False  # повторить до срока
    if not _session_or_park(storage, execution, actor, session_hash, clock):
        return False
    try:
        storage.approve_workflow_gate(execution_id, actor, session_hash, snapshot, now=clock())
    except AuthorizationDenied as exc:
        if not _moved_on(storage, execution):
            _reject_gate(storage, github, execution, str(exc))
        return False
    except sqlite3.Error:
        return False  # ничего не одобрено; повторить в следующем цикле
    try:
        github.review_pending_deployment(run_id, environment_id, True, gate_comment(execution_id))
    except GitHubUnavailable:
        return False  # следующий шаг проверит всё заново и отправит одобрение повторно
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
