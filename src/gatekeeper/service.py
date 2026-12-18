"""Общий путь анализа: используется маршрутом POST /analyses и инструментом агента."""
from datetime import datetime, timezone
from typing import Literal

from gatekeeper.analysis import LocalExplainer, explain_locally, recommend
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubObserver, GitHubUnavailable, Observation, Snapshot
from gatekeeper.storage import Storage


def observe_or_unknown(github: GitHubObserver, settings: Settings, commit_sha: str) -> Snapshot:
    try:
        return github.observe(commit_sha, settings.required_checks)
    except GitHubUnavailable:
        return Snapshot(
            settings.repository, commit_sha, settings.environment, settings.required_checks,
            tuple(
                Observation(
                    check["name"], check["kind"], check["source_id"], "unknown", None,
                    reason="GitHub data is unavailable or invalid",
                )
                for check in settings.required_checks
            ),
            datetime.now(timezone.utc).isoformat(),
        )


def run_analysis(
    storage: Storage, github: GitHubObserver, settings: Settings, explainer: LocalExplainer | None, *,
    commit_sha: str, action: Literal["deploy", "rollback"], explain: bool, actor: str,
    origin: str = "operator", agent_task_id: int | None = None,
) -> dict:
    snapshot = observe_or_unknown(github, settings, commit_sha)
    recommendation = recommend(snapshot, action)
    if explain:
        recommendation = explain_locally(recommendation, explainer)
    return storage.save_analysis(snapshot, recommendation, actor, origin=origin, agent_task_id=agent_task_id)
