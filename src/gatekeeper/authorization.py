from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from gatekeeper.github_client import Snapshot
    from gatekeeper.storage import Storage


class AuthorizationDenied(PermissionError):
    """The requested execution does not meet the authorization requirements."""


def reserve_execution(
    storage: "Storage", approval_id: int, actor: str, session_hash: str, snapshot: "Snapshot"
) -> int:
    return storage.reserve_execution(approval_id, actor, session_hash, snapshot)
