"""Хранилище агента: задачи, шаги, артефакты, уровни возможностей агента.

Mixin подключается к ``gatekeeper.storage.Storage``. Все решения человека
(пауза агента, отзыв об артефакте, повышение возможности агента) требуют
активной сессии оператора и отвергают актора-агента.
"""
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from gatekeeper.authorization import AuthorizationDenied

if TYPE_CHECKING:
    from gatekeeper.config import Settings

AGENT_CAPABILITIES = {"observe": 1, "diagnose": 2, "propose": 3}
AGENT_TASK_STATES = ("queued", "running", "succeeded", "failed", "abandoned", "cancelled")
TERMINAL_TASK_STATES = {"succeeded", "failed", "abandoned", "cancelled"}
ARTIFACT_KINDS = {"diagnosis", "incident_draft", "promotion_dossier", "rollback_proposal"}
ARTIFACT_CAPABILITY = {
    "diagnosis": "diagnose", "incident_draft": "diagnose",
    "promotion_dossier": "diagnose", "rollback_proposal": "propose",
}
INCIDENT_STATES = ("incident", "unverifiable", "failed", "dispatch_unknown")

AGENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    id INTEGER PRIMARY KEY,
    trigger TEXT NOT NULL CHECK (trigger IN ('ci_completed', 'execution_terminal', 'operator_request', 'agent_followup')),
    subject_type TEXT NOT NULL CHECK (subject_type IN ('commit', 'recommendation', 'execution', 'capability')),
    subject_ref TEXT NOT NULL,
    goal TEXT NOT NULL CHECK (goal IN ('analyze', 'diagnose', 'incident_review', 'promotion_dossier')),
    state TEXT NOT NULL CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'abandoned', 'cancelled')),
    model TEXT NOT NULL,
    steps_used INTEGER NOT NULL DEFAULT 0,
    max_steps INTEGER NOT NULL CHECK (max_steps BETWEEN 1 AND 20),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at TEXT, finished_at TEXT,
    summary TEXT, failure_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_tasks_active
    ON agent_tasks(goal, subject_type, subject_ref) WHERE state IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS agent_tool_calls (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES agent_tasks(id),
    step INTEGER NOT NULL,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    policy_decision TEXT NOT NULL,
    result_summary TEXT NOT NULL,
    result_hash TEXT,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS agent_artifacts (
    id INTEGER PRIMARY KEY,
    task_id INTEGER NOT NULL REFERENCES agent_tasks(id),
    kind TEXT NOT NULL CHECK (kind IN ('diagnosis', 'incident_draft', 'promotion_dossier', 'rollback_proposal')),
    recommendation_id INTEGER REFERENCES recommendations(id),
    execution_id INTEGER REFERENCES executions(id),
    capability TEXT,
    content_json TEXT NOT NULL,
    evidence_verified INTEGER NOT NULL CHECK (evidence_verified IN (0, 1)),
    human_feedback TEXT CHECK (human_feedback IN ('confirmed', 'wrong')),
    feedback_by TEXT, feedback_at TEXT,
    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE TABLE IF NOT EXISTS agent_capabilities (
    name TEXT PRIMARY KEY CHECK (name IN ('observe', 'diagnose', 'propose')),
    current_level INTEGER NOT NULL CHECK (current_level BETWEEN 0 AND 3),
    registered_level INTEGER NOT NULL CHECK (registered_level BETWEEN 1 AND 3),
    consecutive_evidence_failures INTEGER NOT NULL DEFAULT 0,
    model TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    downgraded_at TEXT,
    CHECK (current_level <= registered_level)
);
CREATE TABLE IF NOT EXISTS agent_control (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    paused INTEGER NOT NULL CHECK (paused IN (0, 1)),
    changed_by TEXT, changed_at TEXT
);
"""

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"


def _human_only(actor: str) -> None:
    if not isinstance(actor, str) or actor.startswith("agent:") or actor == "system":
        raise AuthorizationDenied("This action requires a human operator")


class AgentStoreMixin:
    # ---- initialization -------------------------------------------------
    def _initialize_agent(self, db: sqlite3.Connection, settings: "Settings") -> None:
        db.execute("INSERT OR IGNORE INTO agent_control (id, paused) VALUES (1, 0)")
        for name, level in AGENT_CAPABILITIES.items():
            inserted = db.execute(
                "INSERT OR IGNORE INTO agent_capabilities (name, current_level, registered_level, model) "
                "VALUES (?, ?, ?, ?)",
                (name, level, level, settings.llm_model),
            )
            if inserted.rowcount:
                self._audit(db, settings.operator_name, "agent_capability_registered", f"{name}:L{level}")
        changed = db.execute(
            "SELECT 1 FROM agent_capabilities WHERE model IS NOT ? LIMIT 1", (settings.llm_model,)
        ).fetchone()
        if changed:
            db.execute(
                f"""UPDATE agent_capabilities SET current_level = registered_level, model = ?,
                       consecutive_evidence_failures = 0, version = version + 1, downgraded_at = {_NOW}""",
                (settings.llm_model,),
            )
            self._audit(db, settings.operator_name, "agent_model_changed", "agent_capabilities_reset")
        # Задачи, оборванные остановкой процесса, не продолжаются молча.
        db.execute(
            f"""UPDATE agent_tasks SET state = 'abandoned', finished_at = {_NOW},
                   failure_reason = 'Process stopped while the task was running'
                WHERE state = 'running'"""
        )

    # ---- helpers ----------------------------------------------------------
    @staticmethod
    def _require_session(db: sqlite3.Connection, actor: str, session_hash: str) -> None:
        _human_only(actor)
        active = db.execute(
            """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
               WHERE sessions.token_hash = ? AND operators.name = ?
               AND operators.active = 1 AND sessions.expires_at > ?""",
            (session_hash, actor, int(time.time())),
        ).fetchone()
        if active is None:
            raise PermissionError("Operator session is no longer active")

    @staticmethod
    def _agent_audit(
        db: sqlite3.Connection, actor: str, action_id: str | None, event: str, evidence: dict, result: str
    ) -> None:
        db.execute(
            "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
            (actor, action_id, event, json.dumps(evidence, ensure_ascii=False, sort_keys=True), result),
        )

    @staticmethod
    def _artifacts(db: sqlite3.Connection, column: str, value) -> list[dict]:
        if column not in {"recommendation_id", "execution_id", "capability"}:
            raise ValueError("Invalid artifact filter")
        rows = db.execute(
            f"""SELECT id, task_id, kind, recommendation_id, execution_id, capability, content_json,
                       evidence_verified, human_feedback, feedback_by, feedback_at, timestamp
                FROM agent_artifacts WHERE {column} = ? ORDER BY id""",
            (value,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["content"] = json.loads(item.pop("content_json"))
            item["evidence_verified"] = bool(item["evidence_verified"])
            result.append(item)
        return result

    def _downgrade_agent_capability(
        self, db: sqlite3.Connection, name: str, level: int, reason: str, actor: str
    ) -> None:
        row = db.execute("SELECT current_level FROM agent_capabilities WHERE name = ?", (name,)).fetchone()
        if row is None or row["current_level"] <= level:
            return
        db.execute(
            f"""UPDATE agent_capabilities SET current_level = ?, version = version + 1,
                   consecutive_evidence_failures = 0, downgraded_at = {_NOW} WHERE name = ?""",
            (level, name),
        )
        self._agent_audit(
            db, actor, None, "agent_capability_downgraded",
            {"capability": name, "from": row["current_level"], "to": level, "reason": reason}, f"L{level}",
        )

    # ---- control -----------------------------------------------------------
    def agent_paused(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT paused FROM agent_control WHERE id = 1").fetchone()
            return bool(row["paused"]) if row else True

    def set_agent_paused(self, paused: bool, actor: str, session_hash: str) -> dict:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, actor, session_hash)
            db.execute(
                f"UPDATE agent_control SET paused = ?, changed_by = ?, changed_at = {_NOW} WHERE id = 1",
                (int(paused), actor),
            )
            cancelled = 0
            if paused:
                cancelled = db.execute(
                    f"""UPDATE agent_tasks SET state = 'cancelled', finished_at = {_NOW},
                           failure_reason = 'Paused by operator' WHERE state IN ('queued', 'running')"""
                ).rowcount
            self._agent_audit(
                db, actor, None, "agent_paused" if paused else "agent_resumed",
                {"cancelled_tasks": cancelled}, "paused" if paused else "running",
            )
            return {"paused": paused, "cancelled_tasks": cancelled}

    # ---- tasks -------------------------------------------------------------
    def create_agent_task(
        self, *, trigger: str, subject_type: str, subject_ref: str, goal: str, model: str, max_steps: int,
        actor: str,
    ) -> int | None:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT paused FROM agent_control WHERE id = 1").fetchone()["paused"]:
                return None
            try:
                cursor = db.execute(
                    """INSERT INTO agent_tasks (trigger, subject_type, subject_ref, goal, state, model, max_steps)
                       VALUES (?, ?, ?, ?, 'queued', ?, ?)""",
                    (trigger, subject_type, subject_ref, goal, model, max_steps),
                )
            except sqlite3.IntegrityError as exc:
                if "agent_tasks" in str(exc) or "UNIQUE" in str(exc):
                    return None
                raise
            self._agent_audit(
                db, actor, f"agent-task:{cursor.lastrowid}", "agent_task_queued",
                {"trigger": trigger, "goal": goal, "subject_type": subject_type, "subject_ref": subject_ref},
                "queued",
            )
            return cursor.lastrowid

    def agent_task_exists(self, goal: str, subject_type: str, subject_ref: str) -> bool:
        with self.connect() as db:
            return db.execute(
                "SELECT 1 FROM agent_tasks WHERE goal = ? AND subject_type = ? AND subject_ref = ? LIMIT 1",
                (goal, subject_type, subject_ref),
            ).fetchone() is not None

    def claim_next_agent_task(self) -> dict | None:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT paused FROM agent_control WHERE id = 1").fetchone()["paused"]:
                return None
            if db.execute("SELECT 1 FROM agent_tasks WHERE state = 'running' LIMIT 1").fetchone():
                return None
            row = db.execute("SELECT * FROM agent_tasks WHERE state = 'queued' ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute(
                f"UPDATE agent_tasks SET state = 'running', started_at = {_NOW} WHERE id = ?", (row["id"],)
            )
            self._agent_audit(
                db, f"agent:{row['model']}", f"agent-task:{row['id']}", "agent_task_started",
                {"goal": row["goal"], "subject_ref": row["subject_ref"]}, "running",
            )
            task = dict(row)
            task["state"] = "running"
            return task

    def agent_task_state(self, task_id: int) -> str | None:
        with self.connect() as db:
            row = db.execute("SELECT state FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            return row["state"] if row else None

    def finish_agent_task(
        self, task_id: int, state: str, actor: str, *, steps_used: int, summary: str | None = None,
        reason: str | None = None,
    ) -> bool:
        if state not in TERMINAL_TASK_STATES:
            raise ValueError("Invalid terminal task state")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            updated = db.execute(
                f"""UPDATE agent_tasks SET state = ?, finished_at = {_NOW}, steps_used = ?,
                       summary = ?, failure_reason = ? WHERE id = ? AND state = 'running'""",
                (state, steps_used, (summary or "")[:1000] or None, (reason or "")[:500] or None, task_id),
            ).rowcount
            if updated:
                self._agent_audit(
                    db, actor, f"agent-task:{task_id}", "agent_task_finished",
                    {"steps_used": steps_used, "reason": reason}, state,
                )
            return bool(updated)

    def record_agent_tool_call(
        self, *, task_id: int, step: int, tool: str, args: dict, decision: str, summary: str,
        result_hash: str | None, actor: str,
    ) -> int:
        args_json = json.dumps(args, ensure_ascii=False, sort_keys=True)[:4000]
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            cursor = db.execute(
                """INSERT INTO agent_tool_calls (task_id, step, tool, args_json, policy_decision,
                       result_summary, result_hash) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (task_id, step, tool[:100], args_json, decision[:200], summary[:2000], result_hash),
            )
            event = (
                "agent_tool_call" if decision == "allowed"
                else "agent_step_rejected" if decision == "invalid" else "agent_tool_denied"
            )
            self._agent_audit(
                db, actor, f"agent-task:{task_id}", event,
                {"step": step, "tool": tool[:100], "args": args_json[:1000], "result_hash": result_hash},
                decision[:200],
            )
            return cursor.lastrowid

    def list_agent_tasks(self, after_id: int = 0, limit: int = 50) -> dict:
        if after_id < 0 or not 1 <= limit <= 100:
            raise ValueError("Invalid pagination")
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM agent_tasks WHERE id > ? ORDER BY id DESC LIMIT ?", (after_id, limit)
            ).fetchall()
            return {"tasks": [dict(row) for row in rows]}

    def get_agent_task(self, task_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            task = dict(row)
            task["tool_calls"] = [
                dict(call) for call in db.execute(
                    "SELECT * FROM agent_tool_calls WHERE task_id = ? ORDER BY id", (task_id,)
                )
            ]
            artifacts = db.execute(
                "SELECT id, kind, evidence_verified FROM agent_artifacts WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()
            task["artifacts"] = [dict(item) for item in artifacts]
            return task

    # ---- artifacts ---------------------------------------------------------
    def add_agent_artifact(
        self, *, task_id: int, kind: str, content: dict, actor: str, evidence_verified: bool,
        recommendation_id: int | None = None, execution_id: int | None = None, capability: str | None = None,
        evidence_failure_limit: int = 3,
    ) -> int:
        if kind not in ARTIFACT_KINDS:
            raise ValueError("Invalid artifact kind")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT state FROM agent_tasks WHERE id = ?", (task_id,)).fetchone()
            if state is None or state["state"] != "running":
                raise AuthorizationDenied("Agent task is not running")
            cursor = db.execute(
                """INSERT INTO agent_artifacts (task_id, kind, recommendation_id, execution_id, capability,
                       content_json, evidence_verified) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (task_id, kind, recommendation_id, execution_id, capability,
                 json.dumps(content, ensure_ascii=False, sort_keys=True), int(evidence_verified)),
            )
            if kind == "diagnosis":
                if evidence_verified:
                    db.execute(
                        "UPDATE agent_capabilities SET consecutive_evidence_failures = 0 WHERE name = 'diagnose'"
                    )
                else:
                    db.execute(
                        """UPDATE agent_capabilities SET consecutive_evidence_failures =
                               consecutive_evidence_failures + 1 WHERE name = 'diagnose'"""
                    )
                    failures = db.execute(
                        "SELECT consecutive_evidence_failures FROM agent_capabilities WHERE name = 'diagnose'"
                    ).fetchone()["consecutive_evidence_failures"]
                    if failures >= evidence_failure_limit:
                        self._downgrade_agent_capability(
                            db, "diagnose", 1, f"{failures} consecutive unverified diagnoses", "system",
                        )
            self._agent_audit(
                db, actor, f"agent-task:{task_id}", "agent_artifact_created",
                {"artifact_id": cursor.lastrowid, "kind": kind, "recommendation_id": recommendation_id,
                 "execution_id": execution_id, "capability": capability},
                "verified" if evidence_verified else "unverified",
            )
            return cursor.lastrowid

    def list_agent_artifacts(self, *, execution_id: int | None = None, capability: str | None = None) -> list[dict]:
        with self.connect() as db:
            if execution_id is not None:
                return self._artifacts(db, "execution_id", execution_id)
            if capability is not None:
                return self._artifacts(db, "capability", capability)
            raise ValueError("An artifact filter is required")

    def record_artifact_feedback(self, artifact_id: int, feedback: str, actor: str, session_hash: str) -> dict:
        if feedback not in {"confirmed", "wrong"}:
            raise ValueError("Invalid feedback")
        from gatekeeper.storage import DecisionConflict

        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, actor, session_hash)
            row = db.execute(
                "SELECT kind, human_feedback FROM agent_artifacts WHERE id = ?", (artifact_id,)
            ).fetchone()
            if row is None:
                raise LookupError("Artifact not found")
            if row["human_feedback"] is not None:
                raise DecisionConflict("Feedback has already been recorded")
            db.execute(
                f"UPDATE agent_artifacts SET human_feedback = ?, feedback_by = ?, feedback_at = {_NOW} WHERE id = ?",
                (feedback, actor, artifact_id),
            )
            self._agent_audit(
                db, actor, f"agent-artifact:{artifact_id}", "agent_artifact_feedback",
                {"artifact_id": artifact_id, "kind": row["kind"]}, feedback,
            )
            if feedback == "wrong":
                capability = ARTIFACT_CAPABILITY[row["kind"]]
                target = AGENT_CAPABILITIES[capability] - 1
                self._downgrade_agent_capability(
                    db, capability, target, f"Operator marked {row['kind']} {artifact_id} as wrong", "system",
                )
            return {"id": artifact_id, "human_feedback": feedback}

    # ---- agent capabilities -------------------------------------------------
    def list_agent_capabilities(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT name, current_level, registered_level, consecutive_evidence_failures, model,
                          version, downgraded_at FROM agent_capabilities ORDER BY registered_level"""
            )]

    def agent_capability_level(self, name: str) -> int:
        with self.connect() as db:
            row = db.execute("SELECT current_level FROM agent_capabilities WHERE name = ?", (name,)).fetchone()
            return row["current_level"] if row else 0

    def promote_agent_capability(self, name: str, actor: str, session_hash: str, reason: str) -> dict:
        from gatekeeper.storage import DecisionConflict

        if name not in AGENT_CAPABILITIES or not reason.strip() or len(reason) > 500:
            raise DecisionConflict("Unknown agent capability or missing reason")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._require_session(db, actor, session_hash)
            row = db.execute(
                "SELECT current_level, registered_level, version FROM agent_capabilities WHERE name = ?", (name,)
            ).fetchone()
            if row["current_level"] >= row["registered_level"]:
                raise DecisionConflict("Agent capability is already at its registered level")
            level = row["current_level"] + 1
            db.execute(
                """UPDATE agent_capabilities SET current_level = ?, version = version + 1,
                       consecutive_evidence_failures = 0 WHERE name = ?""",
                (level, name),
            )
            self._agent_audit(
                db, actor, None, "agent_capability_promoted", {"capability": name, "reason": reason}, f"L{level}",
            )
            return {"name": name, "current_level": level, "version": row["version"] + 1}

    # ---- read models used by agent tools ------------------------------------
    def executions_needing_review(self) -> list[dict]:
        placeholders = ",".join("?" for _ in INCIDENT_STATES)
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                f"""SELECT executions.id, executions.state, approvals.action, approvals.commit_sha,
                           approvals.environment, approvals.recommendation_id
                    FROM executions JOIN approvals ON approvals.id = executions.approval_id
                    WHERE executions.state IN ({placeholders}) ORDER BY executions.id""",
                INCIDENT_STATES,
            )]

    def execution_audit_events(self, execution_id: int) -> list[dict]:
        with self.connect() as db:
            execution = db.execute(
                """SELECT executions.approval_id, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise LookupError("Execution not found")
            rows = db.execute(
                """SELECT id, timestamp, actor, type, evidence, result FROM audit_events
                   WHERE action_id IN (?, ?) ORDER BY id LIMIT 200""",
                (str(execution["recommendation_id"]), f"approval:{execution['approval_id']}"),
            ).fetchall()
            return [dict(row) for row in rows]

    def rollback_target(self, environment: str) -> str | None:
        """SHA непосредственно предыдущего проверенного состояния, если откат имеет смысл."""
        with self.connect() as db:
            sandbox = db.execute(
                "SELECT deployed_sha, revision FROM sandbox WHERE environment = ?", (environment,)
            ).fetchone()
            if sandbox is None or sandbox["deployed_sha"] is None:
                return None
            previous = db.execute(
                """SELECT commit_sha FROM (
                     SELECT approvals.commit_sha, executions.sandbox_revision AS revision FROM executions
                     JOIN approvals ON approvals.id = executions.approval_id
                     WHERE approvals.environment = ? AND executions.state = 'verified_success'
                       AND executions.execution_mode = 'local' AND executions.sandbox_revision < ?
                     UNION ALL
                     SELECT commit_sha, revision FROM sandbox_baselines WHERE environment = ? AND revision < ?
                   ) ORDER BY revision DESC LIMIT 1""",
                (environment, sandbox["revision"], environment, sandbox["revision"]),
            ).fetchone()
            if previous is None or previous["commit_sha"] == sandbox["deployed_sha"]:
                return None
            return previous["commit_sha"]

    def eligible_promotion_ids(self, action: str) -> list[dict]:
        """Те же правила истории, что в promote_capability, только чтение и без порогов."""
        if action not in {"deploy", "rollback"}:
            raise ValueError("Invalid capability")
        with self.connect() as db:
            capability = db.execute(
                "SELECT downgraded_at FROM capabilities WHERE action = ?", (action,)
            ).fetchone()
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            rows = db.execute(
                """SELECT recommendations.id, recommendations.recommendation_json, recommendations.origin,
                          observation_snapshots.snapshot_json, audit_events.timestamp
                   FROM recommendations JOIN observation_snapshots
                     ON observation_snapshots.id = recommendations.snapshot_id
                   JOIN audit_events ON audit_events.action_id = CAST(recommendations.id AS TEXT)
                     AND audit_events.type = 'analysis_created' ORDER BY recommendations.id"""
            ).fetchall()
        cutoff = (
            datetime.fromisoformat(capability["downgraded_at"].replace("Z", "+00:00"))
            if capability and capability["downgraded_at"] else None
        )
        now = datetime.now(timezone.utc)
        eligible = []
        for row in rows:
            snapshot = json.loads(row["snapshot_json"])
            recommendation = json.loads(row["recommendation_json"])
            timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            if (
                (cutoff is None or timestamp > cutoff) and timestamp <= now
                and recommendation.get("subject_action", "deploy") == action
                and json.dumps(snapshot["required_checks"], sort_keys=True, separators=(",", ":"))
                == policy["checks_json"]
            ):
                eligible.append({
                    "id": row["id"], "origin": row["origin"], "action": recommendation["action"],
                    "commit_sha": snapshot["commit_sha"], "timestamp": row["timestamp"],
                })
        return eligible
