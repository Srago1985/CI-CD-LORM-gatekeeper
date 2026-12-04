from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubObserver, GitHubUnavailable
from gatekeeper.storage import Storage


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
