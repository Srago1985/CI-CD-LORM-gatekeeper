"""Фоновое отслеживание учебного workflow (feature 004).

Трекер детерминирован: он читает GitHub и SQLite и продвигает операции режима
workflow теми же шагами и проверками разрешения, что выполнялись раньше внутри
запроса. Он не делает dispatch и никогда не повторяет его.
"""
import logging
import sqlite3
import threading

from gatekeeper.config import Settings
from gatekeeper.execution import Clock, advance_workflow, system_clock
from gatekeeper.github_client import GitHubWorkflowObserver
from gatekeeper.storage import Storage

logger = logging.getLogger(__name__)


class WorkflowTracker:
    def __init__(
        self, storage: Storage, github: GitHubWorkflowObserver, settings: Settings,
        *, clock: Clock = system_clock,
    ):
        self.storage = storage
        self.github = github
        self.settings = settings
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def recover(self) -> dict:
        """Перед запуском цикла: см. Storage.recover_workflow_executions."""
        result = self.storage.recover_workflow_executions(self.settings.workflow_timeout)
        if result["dispatch_unknown"] or result["resumed"]:
            logger.info("Workflow tracker recovery: %s", result)
        return result

    def tick(self) -> None:
        """Один цикл: шаг для каждой отслеживаемой операции."""
        for execution_id in self.storage.workflow_executions_to_track():
            if self._stop.is_set():
                return
            execution = self.storage.get_tracked_execution(execution_id)
            if execution is None:
                continue
            try:
                advance_workflow(
                    self.storage, self.github, self.settings, execution_id,
                    execution["tracking_actor"], execution["tracking_session_hash"], clock=self.clock,
                )
            except sqlite3.Error:
                # Хранилище недоступно: состояние не изменилось, повторим в следующем цикле.
                logger.exception("Workflow tracker storage error for execution %s", execution_id)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except sqlite3.Error:
                logger.exception("Workflow tracker storage error")
            except Exception:  # noqa: BLE001 — трекер не должен падать молча и навсегда
                logger.exception("Workflow tracker error")
            self._stop.wait(self.settings.workflow_poll_seconds)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="gatekeeper-workflow", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
