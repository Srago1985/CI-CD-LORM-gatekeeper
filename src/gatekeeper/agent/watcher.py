"""Фоновый наблюдатель: замечает события и ставит задачи агенту (research R8).

Наблюдатель детерминирован: он только читает GitHub и SQLite и ставит задачи.
Одновременно выполняется одна задача.
"""
import logging
import sqlite3
import threading

from gatekeeper.agent.runner import AgentRunner
from gatekeeper.github_client import GitHubUnavailable

logger = logging.getLogger(__name__)
RECENT_COMMITS = 5


class AgentWatcher:
    def __init__(self, runner: AgentRunner):
        self.runner = runner
        self.storage = runner.storage
        self.settings = runner.settings
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _queue(self, **task) -> None:
        self.storage.create_agent_task(
            model=self.runner.model.name, max_steps=self.settings.agent_max_steps,
            actor=self.runner.actor, **task,
        )

    def poll(self) -> None:
        if self.storage.agent_paused():
            return
        try:
            commits = self.runner.github.list_recent_commits(self.settings.agent_branch, RECENT_COMMITS)
        except GitHubUnavailable:
            commits = []
        for sha in commits:
            try:
                snapshot = self.runner.github.observe(sha, self.settings.required_checks)
            except GitHubUnavailable:
                continue
            if not snapshot.observations or any(item.status != "completed" for item in snapshot.observations):
                continue
            key = f"{sha}:{snapshot.fingerprint[:16]}"
            if not self.storage.agent_task_exists("analyze", "commit", key):
                self._queue(trigger="ci_completed", subject_type="commit", subject_ref=key, goal="analyze")
        for execution in self.storage.executions_needing_review():
            ref = str(execution["id"])
            if not self.storage.agent_task_exists("incident_review", "execution", ref):
                self._queue(
                    trigger="execution_terminal", subject_type="execution", subject_ref=ref, goal="incident_review",
                )

    def tick(self) -> None:
        """Один цикл: опрос и выполнение всех поставленных задач."""
        self.poll()
        while not self._stop.is_set() and self.runner.run_next() is not None:
            pass

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except sqlite3.Error:
                logger.exception("Agent watcher storage error")
            except Exception:  # noqa: BLE001 — наблюдатель не должен падать молча и навсегда
                logger.exception("Agent watcher error")
            self._stop.wait(self.settings.agent_poll_seconds)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="gatekeeper-agent", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
