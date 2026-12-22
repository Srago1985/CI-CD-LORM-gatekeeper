import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from gatekeeper.agent.store import AGENT_SCHEMA, AgentStoreMixin
from gatekeeper.authorization import AuthorizationDenied

if TYPE_CHECKING:
    from gatekeeper.analysis import Recommendation
    from gatekeeper.config import Settings
    from gatekeeper.github_client import Snapshot


class DecisionConflict(ValueError):
    pass


AGENT_ACTOR_PREFIX = "agent:"


def reject_agent_actor(actor: str) -> None:
    """Human decisions are never accepted from the agent, whatever reaches this method."""
    if not isinstance(actor, str) or actor.startswith(AGENT_ACTOR_PREFIX) or actor == "system":
        raise AuthorizationDenied("This action requires a human operator")


# Executions in these states are unfinished: they block new executions and can be
# closed by an operator review.
UNRESOLVED_STATES = (
    "reserved", "dispatching", "running", "verifying", "sandbox_applied",
    "awaiting_confirmation", "dispatch_unknown", "unverifiable", "incident",
)
UNRESOLVED_STATES_SQL = "(" + ", ".join(f"'{state}'" for state in UNRESOLVED_STATES) + ")"
# Workflow executions the background tracker advances (feature 004).
TRACKED_WORKFLOW_STATES = ("running", "verifying", "sandbox_applied")


# action_id of an audit event names the object the event is about. A bare
# number is a recommendation id (the original format); other objects carry a
# prefix. Unknown values are reported as they are, without guessing.
AUDIT_SUBJECT_PREFIXES = {
    "approval": "approval",
    "execution": "execution",
    "agent-task": "agent_task",
    "agent-artifact": "agent_artifact",
}


def audit_subject(action_id: str | None) -> tuple[str | None, int | None]:
    if action_id is None:
        return None, None
    if action_id.isdecimal():
        return "recommendation", int(action_id)
    prefix, _, number = action_id.partition(":")
    if prefix in AUDIT_SUBJECT_PREFIXES and number.isdecimal():
        return AUDIT_SUBJECT_PREFIXES[prefix], int(number)
    return "unknown", None

class Storage(AgentStoreMixin):
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            yield connection
        finally:
            connection.close()

    def initialize(self, settings: "Settings") -> None:
        from gatekeeper.auth import hash_password

        with self.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS operators (
                    name TEXT PRIMARY KEY, password_hash TEXT NOT NULL,
                    active INTEGER NOT NULL CHECK (active IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY, operator_name TEXT NOT NULL
                        REFERENCES operators(name),
                    csrf_hash TEXT NOT NULL, expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY, timestamp TEXT NOT NULL DEFAULT
                        (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                    actor TEXT NOT NULL, action_id TEXT, type TEXT NOT NULL,
                    evidence TEXT NOT NULL, result TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sandbox (
                    environment TEXT PRIMARY KEY, deployed_sha TEXT,
                    health_status TEXT NOT NULL, revision INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sandbox_baselines (
                    environment TEXT PRIMARY KEY, commit_sha TEXT NOT NULL, revision INTEGER NOT NULL,
                    recommendation_id INTEGER NOT NULL REFERENCES recommendations(id),
                    snapshot_fingerprint TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS release_contexts (
                    id INTEGER PRIMARY KEY, repository TEXT NOT NULL,
                    commit_sha TEXT NOT NULL, environment TEXT NOT NULL,
                    UNIQUE (repository, commit_sha, environment)
                );
                CREATE TABLE IF NOT EXISTS observation_snapshots (
                    id INTEGER PRIMARY KEY, context_id INTEGER NOT NULL REFERENCES release_contexts(id),
                    fingerprint TEXT NOT NULL, snapshot_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recommendations (
                    id INTEGER PRIMARY KEY, snapshot_id INTEGER NOT NULL REFERENCES observation_snapshots(id),
                    recommendation_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_scope (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    repository TEXT NOT NULL, environment TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS project_policy (
                    id INTEGER PRIMARY KEY CHECK (id = 1), checks_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS promotion_policy (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    min_count INTEGER, min_period_seconds INTEGER
                );
                CREATE TABLE IF NOT EXISTS capabilities (
                    action TEXT PRIMARY KEY, current_level INTEGER NOT NULL CHECK (current_level BETWEEN 0 AND 4),
                    version INTEGER NOT NULL, downgraded_at TEXT
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY, recommendation_id INTEGER NOT NULL UNIQUE REFERENCES recommendations(id),
                    action TEXT NOT NULL, commit_sha TEXT NOT NULL, environment TEXT NOT NULL,
                    snapshot_fingerprint TEXT NOT NULL, operator_name TEXT NOT NULL REFERENCES operators(name),
                    decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
                    consumed INTEGER NOT NULL DEFAULT 0 CHECK (consumed IN (0, 1)),
                    capability_version INTEGER NOT NULL,
                    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
                CREATE TABLE IF NOT EXISTS executions (
                    id INTEGER PRIMARY KEY, approval_id INTEGER NOT NULL UNIQUE REFERENCES approvals(id),
                    state TEXT NOT NULL, snapshot_fingerprint TEXT NOT NULL, github_run_id INTEGER UNIQUE,
                    actual_sha TEXT, outcome TEXT, sandbox_revision INTEGER, execution_mode TEXT,
                    dispatched_at INTEGER, deadline_at INTEGER, launched_by TEXT,
                    launch_session_hash TEXT, resume_state TEXT, gate_approved_at INTEGER,
                    confirmed_by TEXT, confirm_session_hash TEXT,
                    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
                """ + AGENT_SCHEMA
            )
            with db:
                db.execute("BEGIN IMMEDIATE")
                columns = {row["name"] for row in db.execute("PRAGMA table_info(executions)")}
                if "sandbox_revision" not in columns:
                    db.execute("ALTER TABLE executions ADD COLUMN sandbox_revision INTEGER")
                if "execution_mode" not in columns:
                    db.execute("ALTER TABLE executions ADD COLUMN execution_mode TEXT")
                for column, column_type in (
                    ("dispatched_at", "INTEGER"), ("deadline_at", "INTEGER"), ("launched_by", "TEXT"),
                    ("launch_session_hash", "TEXT"), ("resume_state", "TEXT"),
                    ("gate_approved_at", "INTEGER"), ("confirmed_by", "TEXT"),
                    ("confirm_session_hash", "TEXT"),
                ):
                    if column not in columns:
                        db.execute(f"ALTER TABLE executions ADD COLUMN {column} {column_type}")
                recommendation_columns = {row["name"] for row in db.execute("PRAGMA table_info(recommendations)")}
                if "origin" not in recommendation_columns:
                    db.execute(
                        "ALTER TABLE recommendations ADD COLUMN origin TEXT NOT NULL DEFAULT 'operator' "
                        "CHECK (origin IN ('operator', 'agent'))"
                    )
                if "agent_task_id" not in recommendation_columns:
                    db.execute("ALTER TABLE recommendations ADD COLUMN agent_task_id INTEGER REFERENCES agent_tasks(id)")
                if "dedupe_key" not in recommendation_columns:
                    db.execute("ALTER TABLE recommendations ADD COLUMN dedupe_key TEXT")
                db.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS recommendations_agent_dedupe "
                    "ON recommendations(dedupe_key) WHERE dedupe_key IS NOT NULL"
                )
                self._initialize_agent(db, settings)
                operators = db.execute("SELECT name FROM operators").fetchall()
                if not operators:
                    db.execute(
                        "INSERT INTO operators VALUES (?, ?, 1)",
                        (settings.operator_name, hash_password(settings.operator_password)),
                    )
                    self._audit(db, settings.operator_name, "operator_initialized", "created")
                elif len(operators) != 1 or operators[0]["name"] != settings.operator_name:
                    raise ValueError("Configured operator does not match the existing database")
                scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
                if scope is None:
                    db.execute(
                        "INSERT INTO project_scope VALUES (1, ?, ?)",
                        (settings.repository, settings.environment),
                    )
                elif scope["repository"] != settings.repository or scope["environment"] != settings.environment:
                    raise ValueError("Configured repository or environment does not match the existing database")
                for action in ("deploy", "rollback"):
                    inserted = db.execute(
                        "INSERT OR IGNORE INTO capabilities VALUES (?, 3, 1, NULL)", (action,)
                    )
                    if inserted.rowcount:
                        self._audit(db, settings.operator_name, "capability_registered", f"{action}:L3")
                checks_json = json.dumps(settings.required_checks, sort_keys=True, separators=(",", ":"))
                policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
                if policy is None:
                    db.execute("INSERT INTO project_policy VALUES (1, ?)", (checks_json,))
                elif policy["checks_json"] != checks_json:
                    db.execute("UPDATE project_policy SET checks_json = ? WHERE id = 1", (checks_json,))
                    db.execute(
                        """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                                  downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"""
                    )
                    self._audit(db, settings.operator_name, "check_policy_changed", "capabilities_reset")
                promotion_policy = db.execute(
                    "SELECT min_count, min_period_seconds FROM promotion_policy WHERE id = 1"
                ).fetchone()
                thresholds = (settings.promotion_min_count, settings.promotion_min_period_seconds)
                if promotion_policy is None:
                    db.execute("INSERT INTO promotion_policy VALUES (1, ?, ?)", thresholds)
                    if db.execute("SELECT 1 FROM capabilities WHERE current_level > 3").fetchone():
                        db.execute(
                            """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                                      downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"""
                        )
                        self._audit(db, settings.operator_name, "promotion_policy_changed", "capabilities_reset")
                elif tuple(promotion_policy) != thresholds:
                    db.execute(
                        "UPDATE promotion_policy SET min_count = ?, min_period_seconds = ? WHERE id = 1",
                        thresholds,
                    )
                    db.execute(
                        """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                                  downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"""
                    )
                    self._audit(db, settings.operator_name, "promotion_policy_changed", "capabilities_reset")
                db.execute(
                    "INSERT OR IGNORE INTO sandbox VALUES (?, NULL, 'uninitialized', 0)",
                    (settings.environment,),
                )

    @staticmethod
    def _audit(db: sqlite3.Connection, actor: str, event: str, result: str) -> None:
        db.execute(
            "INSERT INTO audit_events (actor, type, evidence, result) VALUES (?, ?, ?, ?)",
            (actor, event, "{}", result),
        )

    def get_operator(self, name: str) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT name, password_hash, active FROM operators WHERE name = ?", (name,)
            ).fetchone()
            return dict(row) if row else None

    def initialize_sandbox(
        self, recommendation_id: int, actor: str, session_hash: str, snapshot: "Snapshot",
        *, commit_sha: str, environment: str, fingerprint: str,
    ) -> dict:
        reject_agent_actor(actor)
        from gatekeeper.analysis import recommend

        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                     AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            if active is None:
                raise PermissionError("Operator session is no longer active")
            analysis = db.execute(
                """SELECT observation_snapshots.fingerprint, recommendation_json
                   FROM recommendations JOIN observation_snapshots
                     ON observation_snapshots.id = recommendations.snapshot_id
                   WHERE recommendations.id = ?""", (recommendation_id,),
            ).fetchone()
            scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            if analysis is None:
                raise LookupError("Recommendation not found")
            recommendation = json.loads(analysis["recommendation_json"])
            if (
                scope is None or policy is None or snapshot.repository != scope["repository"]
                or environment != scope["environment"] or snapshot.environment != environment
                or snapshot.commit_sha != commit_sha or snapshot.fingerprint != fingerprint
                or analysis["fingerprint"] != fingerprint or recommendation["action"] != "deploy"
                or recommendation.get("subject_action", "deploy") != "deploy"
                or recommend(snapshot).action != "deploy"
                or json.dumps(snapshot.required_checks, sort_keys=True, separators=(",", ":")) != policy["checks_json"]
            ):
                raise DecisionConflict("Baseline does not match the current CI and recommendation")
            if db.execute(
                "SELECT 1 FROM executions WHERE state IN " + UNRESOLVED_STATES_SQL + " LIMIT 1"
            ).fetchone():
                raise DecisionConflict("An unresolved execution requires review")
            updated = db.execute(
                """UPDATE sandbox SET deployed_sha = ?, health_status = 'healthy', revision = 1
                   WHERE environment = ? AND deployed_sha IS NULL AND health_status = 'uninitialized' AND revision = 0""",
                (commit_sha, environment),
            )
            if updated.rowcount != 1:
                raise DecisionConflict("Sandbox has already been initialized")
            db.execute(
                "INSERT INTO sandbox_baselines VALUES (?, ?, 1, ?, ?)",
                (environment, commit_sha, recommendation_id, fingerprint),
            )
            db.execute(
                """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                          downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"""
            )
            evidence = json.dumps({
                "recommendation_id": recommendation_id, "commit_sha": commit_sha, "environment": environment,
                "snapshot_fingerprint": fingerprint, "observed_at": snapshot.observed_at, "revision": 1,
            })
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                (actor, str(recommendation_id), "sandbox_initialized", evidence, "verified_baseline"),
            )
            return {"environment": environment, "deployed_sha": commit_sha, "revision": 1}

    def save_analysis(
        self, snapshot: "Snapshot", recommendation: "Recommendation", actor: str, *,
        origin: str = "operator", agent_task_id: int | None = None,
    ) -> dict:
        if origin not in {"operator", "agent"} or (origin == "agent") != (agent_task_id is not None):
            raise ValueError("Invalid recommendation origin")
        dedupe_key = (
            f"{snapshot.fingerprint}:{recommendation.subject_action}" if origin == "agent" else None
        )
        snapshot_data = asdict(snapshot)
        snapshot_data["fingerprint"] = snapshot.fingerprint
        recommendation_data = asdict(recommendation)
        snapshot_json = json.dumps(snapshot_data, ensure_ascii=False, sort_keys=True)
        recommendation_json = json.dumps(recommendation_data, ensure_ascii=False, sort_keys=True)
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            if (
                scope is None or policy is None or snapshot.repository != scope["repository"]
                or snapshot.environment != scope["environment"]
                or json.dumps(snapshot.required_checks, sort_keys=True, separators=(",", ":")) != policy["checks_json"]
            ):
                raise DecisionConflict("Analysis does not match the current project policy")
            if dedupe_key is not None:
                existing = db.execute(
                    "SELECT id FROM recommendations WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone()
                if existing is not None:
                    duplicate = self._analysis_row(db, existing["id"])
                    duplicate["agent_artifacts"] = self._artifacts(db, "recommendation_id", existing["id"])
                    duplicate["duplicate"] = True
                    return duplicate
            db.execute(
                "INSERT OR IGNORE INTO release_contexts (repository, commit_sha, environment) VALUES (?, ?, ?)",
                (snapshot.repository, snapshot.commit_sha, snapshot.environment),
            )
            context = db.execute(
                "SELECT id FROM release_contexts WHERE repository = ? AND commit_sha = ? AND environment = ?",
                (snapshot.repository, snapshot.commit_sha, snapshot.environment),
            ).fetchone()
            snapshot_cursor = db.execute(
                "INSERT INTO observation_snapshots (context_id, fingerprint, snapshot_json) VALUES (?, ?, ?)",
                (context["id"], snapshot.fingerprint, snapshot_json),
            )
            snapshot_id = snapshot_cursor.lastrowid
            recommendation_cursor = db.execute(
                "INSERT INTO recommendations (snapshot_id, recommendation_json, origin, agent_task_id, dedupe_key) "
                "VALUES (?, ?, ?, ?, ?)",
                (snapshot_id, recommendation_json, origin, agent_task_id, dedupe_key),
            )
            recommendation_id = recommendation_cursor.lastrowid
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                (actor, str(recommendation_id), "analysis_created", snapshot_json, recommendation.action),
            )
        return {
            "snapshot_id": snapshot_id,
            "recommendation_id": recommendation_id,
            "snapshot": json.loads(snapshot_json),
            "recommendation": json.loads(recommendation_json),
            "origin": origin,
            "agent_task_id": agent_task_id,
            "agent_artifacts": [],
        }

    @staticmethod
    def _analysis_row(db: sqlite3.Connection, recommendation_id: int) -> dict | None:
        row = db.execute(
            """SELECT recommendations.id AS recommendation_id, observation_snapshots.id AS snapshot_id,
                      recommendations.recommendation_json, observation_snapshots.snapshot_json,
                      recommendations.origin, recommendations.agent_task_id
               FROM recommendations JOIN observation_snapshots
               ON observation_snapshots.id = recommendations.snapshot_id
               WHERE recommendations.id = ?""",
            (recommendation_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "snapshot_id": row["snapshot_id"], "recommendation_id": row["recommendation_id"],
            "snapshot": json.loads(row["snapshot_json"]),
            "recommendation": json.loads(row["recommendation_json"]),
            "origin": row["origin"], "agent_task_id": row["agent_task_id"],
        }

    def get_analysis(self, recommendation_id: int) -> dict | None:
        with self.connect() as db:
            result = self._analysis_row(db, recommendation_id)
            if result is not None:
                result["agent_artifacts"] = self._artifacts(db, "recommendation_id", recommendation_id)
            return result

    def get_decision(self, recommendation_id: int) -> dict | None:
        with self.connect() as db:
            # execution_id lets the page find the operation again after a reload or a
            # new login, e.g. to confirm a parked workflow execution (feature 004).
            row = db.execute(
                """SELECT approvals.id, approvals.action, approvals.decision, approvals.consumed,
                          approvals.operator_name, approvals.timestamp, approvals.capability_version,
                          executions.id AS execution_id
                   FROM approvals LEFT JOIN executions ON executions.approval_id = approvals.id
                   WHERE approvals.recommendation_id = ?""", (recommendation_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_audit(self, after_id: int, limit: int) -> dict:
        if after_id < 0 or not 1 <= limit <= 200:
            raise ValueError("Invalid audit pagination")
        with self.connect() as db:
            rows = db.execute(
                """SELECT audit_events.id, audit_events.timestamp, audit_events.actor,
                          audit_events.action_id, audit_events.type, audit_events.evidence,
                          audit_events.result, observation_snapshots.snapshot_json,
                          recommendations.recommendation_json
                   FROM audit_events
                   LEFT JOIN recommendations ON CAST(recommendations.id AS TEXT) = audit_events.action_id
                   LEFT JOIN observation_snapshots ON observation_snapshots.id = recommendations.snapshot_id
                   WHERE audit_events.id > ? ORDER BY audit_events.id LIMIT ?""",
                (after_id, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            events = []
            for row in rows[:limit]:
                event = dict(row)
                snapshot_json = event.pop("snapshot_json")
                recommendation_json = event.pop("recommendation_json")
                event["snapshot"] = json.loads(snapshot_json) if snapshot_json else None
                event["recommendation"] = json.loads(recommendation_json) if recommendation_json else None
                event["subject_type"], event["subject_id"] = audit_subject(event["action_id"])
                events.append(event)
            return {"events": events, "next_after_id": events[-1]["id"] if has_more else None}

    def record_decision(
        self, recommendation_id: int, actor: str, session_hash: str, *,
        decision: str, action: str, commit_sha: str, environment: str, fingerprint: str,
    ) -> dict:
        reject_agent_actor(actor)
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            if active is None:
                raise PermissionError("Operator session is no longer active")
            row = db.execute(
                """SELECT recommendations.recommendation_json, observation_snapshots.snapshot_json,
                          observation_snapshots.fingerprint
                   FROM recommendations JOIN observation_snapshots
                   ON observation_snapshots.id = recommendations.snapshot_id
                   WHERE recommendations.id = ?""",
                (recommendation_id,),
            ).fetchone()
            if row is None:
                raise LookupError("Recommendation not found")
            snapshot = json.loads(row["snapshot_json"])
            recommendation = json.loads(row["recommendation_json"])
            scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            expected_action = recommendation.get(
                "subject_action", "rollback" if recommendation["action"] == "rollback" else "deploy"
            )
            if (
                action != expected_action or snapshot["commit_sha"] != commit_sha
                or snapshot["environment"] != environment or row["fingerprint"] != fingerprint
                or snapshot["repository"] != scope["repository"] or environment != scope["environment"]
                or json.dumps(snapshot["required_checks"], sort_keys=True, separators=(",", ":")) != policy["checks_json"]
            ):
                raise DecisionConflict("Decision context does not match the recommendation")
            if decision == "approved" and recommendation["action"] != action:
                raise DecisionConflict("A delay recommendation cannot be approved for execution")
            if db.execute(
                "SELECT 1 FROM approvals WHERE recommendation_id = ?", (recommendation_id,)
            ).fetchone():
                raise DecisionConflict("Recommendation already has a decision")
            capability = db.execute(
                "SELECT version FROM capabilities WHERE action = ?", (action,)
            ).fetchone()
            if capability is None:
                raise DecisionConflict("Unknown capability")
            cursor = db.execute(
                """INSERT INTO approvals
                   (recommendation_id, action, commit_sha, environment, snapshot_fingerprint,
                    operator_name, decision, capability_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (recommendation_id, action, commit_sha, environment, fingerprint,
                 actor, decision, capability["version"]),
            )
            result = {
                "id": cursor.lastrowid, "recommendation_id": recommendation_id, "action": action,
                "commit_sha": commit_sha, "environment": environment,
                "snapshot_fingerprint": fingerprint, "operator": actor, "decision": decision,
            }
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                (actor, str(recommendation_id), "decision_recorded", json.dumps(result), decision),
            )
            return result

    def reserve_execution(
        self, approval_id: int, actor: str, session_hash: str, snapshot: "Snapshot", *,
        require_baseline: bool = False,
    ) -> int:
        reject_agent_actor(actor)
        from gatekeeper.analysis import recommend

        denial = None
        execution_id = None
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            approval = db.execute(
                """SELECT approvals.*, operators.active AS approver_active,
                          capabilities.current_level, capabilities.version AS current_version
                   FROM approvals JOIN operators ON operators.name = approvals.operator_name
                   JOIN capabilities ON capabilities.action = approvals.action
                   WHERE approvals.id = ?""",
                (approval_id,),
            ).fetchone()
            scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            if active is None:
                denial = "Operator session is no longer active"
            elif approval is None:
                denial = "Approval not found"
            elif not approval["approver_active"] or approval["decision"] != "approved" or approval["consumed"]:
                denial = "Approval is inactive, rejected, or already consumed"
            elif approval["current_level"] != 4 or approval["current_version"] != approval["capability_version"]:
                denial = "Capability level or version does not permit execution"
            elif require_baseline and db.execute(
                "SELECT 1 FROM sandbox_baselines WHERE environment = ?", (approval["environment"],)
            ).fetchone() is None:
                denial = "A verified sandbox baseline is required"
            elif (
                snapshot.repository != scope["repository"] or snapshot.environment != scope["environment"]
                or json.dumps(snapshot.required_checks, sort_keys=True, separators=(",", ":")) != policy["checks_json"]
                or snapshot.environment != approval["environment"]
                or snapshot.commit_sha != approval["commit_sha"]
                or snapshot.fingerprint != approval["snapshot_fingerprint"]
                or recommend(snapshot, approval["action"]).action != approval["action"]
            ):
                denial = "Current CI or execution context does not match approval"
            elif db.execute(
                "SELECT 1 FROM executions WHERE state IN " + UNRESOLVED_STATES_SQL + " LIMIT 1"
            ).fetchone():
                denial = "An unresolved execution requires review"
            if denial is not None:
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, f"approval:{approval_id}", "execution_denied", "{}", denial),
                )
            else:
                db.execute("UPDATE approvals SET consumed = 1 WHERE id = ?", (approval_id,))
                cursor = db.execute(
                    "INSERT INTO executions (approval_id, state, snapshot_fingerprint) VALUES (?, 'reserved', ?)",
                    (approval_id, snapshot.fingerprint),
                )
                execution_id = cursor.lastrowid
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(approval["recommendation_id"]), "execution_reserved",
                     json.dumps({"approval_id": approval_id, "execution_id": execution_id}), "reserved"),
                )
        if denial is not None:
            raise AuthorizationDenied(denial)
        if execution_id is None:
            raise RuntimeError("Execution reservation did not produce an ID")
        return execution_id

    def get_execution(self, execution_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT executions.id, executions.approval_id, executions.state,
                          executions.github_run_id, executions.actual_sha, executions.outcome,
                          executions.sandbox_revision, executions.execution_mode,
                          executions.dispatched_at, executions.deadline_at, executions.launched_by,
                          executions.resume_state, executions.gate_approved_at,
                          executions.timestamp, approvals.recommendation_id, approvals.action,
                          approvals.commit_sha, approvals.environment, approvals.operator_name
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            return dict(row) if row else None

    def get_approval_context(self, approval_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT commit_sha, environment, action FROM approvals WHERE id = ?", (approval_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_capabilities(self) -> list[dict]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT action, current_level, version, downgraded_at FROM capabilities ORDER BY action"
            )]

    def get_sandbox_revision(self, environment: str) -> int:
        with self.connect() as db:
            row = db.execute("SELECT revision FROM sandbox WHERE environment = ?", (environment,)).fetchone()
            if row is None:
                raise LookupError("Sandbox not found")
            return row["revision"]

    def block_reserved_execution(self, execution_id: int, reason: str) -> None:
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Invalid blocking reason")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution = db.execute(
                """SELECT executions.state, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if execution is None or execution["state"] != "reserved":
                raise DecisionConflict("Execution is not reserved")
            db.execute("UPDATE executions SET state = 'blocked', outcome = ? WHERE id = ?", (reason, execution_id))
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(execution["recommendation_id"]), "execution_blocked",
                 json.dumps({"execution_id": execution_id, "reason": reason}), "blocked"),
            )

    def _check_execution_authorization(
        self, db: sqlite3.Connection, execution_id: int, actor: str,
        session_hash: str, snapshot: "Snapshot", expected_state: str, *,
        rollback_already_demoted: bool = False,
    ) -> tuple[sqlite3.Row | None, str | None]:
        from gatekeeper.analysis import recommend

        denial = None
        active = db.execute(
            """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
               WHERE sessions.token_hash = ? AND operators.name = ?
               AND operators.active = 1 AND sessions.expires_at > ?""",
            (session_hash, actor, int(time.time())),
        ).fetchone()
        execution = db.execute(
            """SELECT executions.state, executions.github_run_id, executions.actual_sha,
                      executions.sandbox_revision, executions.execution_mode,
                      executions.snapshot_fingerprint AS execution_fingerprint,
                      approvals.*, operators.active AS approver_active,
                      capabilities.current_level, capabilities.version AS current_version
               FROM executions JOIN approvals ON approvals.id = executions.approval_id
               JOIN operators ON operators.name = approvals.operator_name
               JOIN capabilities ON capabilities.action = approvals.action
               WHERE executions.id = ?""",
            (execution_id,),
        ).fetchone()
        scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
        policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
        if active is None:
            denial = "Operator session is no longer active"
        elif execution is None or execution["state"] != expected_state:
            denial = f"Execution is not {expected_state}"
        elif (
            not execution["approver_active"] or execution["decision"] != "approved"
            or not execution["consumed"]
            or (
                rollback_already_demoted
                and (execution["action"] != "rollback" or execution["current_level"] != 3
                     or execution["current_version"] != execution["capability_version"] + 1)
            )
            or (
                not rollback_already_demoted
                and (execution["current_level"] != 4
                     or execution["current_version"] != execution["capability_version"])
            )
        ):
            denial = "Approval or capability is no longer valid"
        elif (
            scope is None or policy is None or snapshot.repository != scope["repository"]
            or snapshot.environment != scope["environment"]
            or json.dumps(snapshot.required_checks, sort_keys=True, separators=(",", ":")) != policy["checks_json"]
            or snapshot.commit_sha != execution["commit_sha"]
            or snapshot.environment != execution["environment"]
            or snapshot.fingerprint != execution["snapshot_fingerprint"]
            or snapshot.fingerprint != execution["execution_fingerprint"]
            or recommend(snapshot, execution["action"]).action != execution["action"]
        ):
            denial = "Current CI or execution context does not match approval"
        return execution, denial

    def begin_dispatch(
        self, execution_id: int, actor: str, session_hash: str, snapshot: "Snapshot",
        *, timeout: int | None = None, now: int | None = None,
    ) -> None:
        if timeout is not None and (type(timeout) is not int or timeout <= 0):
            raise ValueError("Invalid workflow timeout")
        dispatched_at = int(time.time()) if now is None else now
        deadline_at = None if timeout is None else dispatched_at + timeout
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, "reserved"
            )
            if denial is not None:
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, f"execution:{execution_id}", "dispatch_denied", "{}", denial),
                )
            else:
                if execution is None:
                    raise RuntimeError("Authorized execution is missing")
                # The deadline and the launching session let the background tracker
                # finish the operation later, also after a restart (feature 004).
                db.execute(
                    """UPDATE executions SET state = 'dispatching', dispatched_at = ?, deadline_at = ?,
                              launched_by = ?, launch_session_hash = ? WHERE id = ?""",
                    (dispatched_at, deadline_at, actor, session_hash, execution_id),
                )
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(execution["recommendation_id"]), "dispatch_started",
                     json.dumps({"execution_id": execution_id, "deadline_at": deadline_at}),
                     "dispatching"),
                )
        if denial is not None:
            raise AuthorizationDenied(denial)

    def apply_local_sandbox(
        self, execution_id: int, actor: str, session_hash: str,
        snapshot: "Snapshot", expected_revision: int,
    ) -> None:
        self._apply_sandbox(
            execution_id, actor, session_hash, snapshot, expected_revision,
            expected_state="reserved",
        )

    def apply_workflow_sandbox(
        self, execution_id: int, actor: str, session_hash: str,
        snapshot: "Snapshot", expected_revision: int,
    ) -> None:
        self._apply_sandbox(
            execution_id, actor, session_hash, snapshot, expected_revision,
            expected_state="verifying",
        )

    def _apply_sandbox(
        self, execution_id: int, actor: str, session_hash: str,
        snapshot: "Snapshot", expected_revision: int, *, expected_state: str,
    ) -> None:
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid sandbox revision")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, expected_state
            )
            if denial is None:
                if execution is None:
                    raise RuntimeError("Authorized execution is missing")
                if execution["action"] not in {"deploy", "rollback"}:
                    denial = "Only a deployment can update the sandbox"
                elif expected_state == "verifying" and execution["action"] != "deploy":
                    denial = "Workflow-backed execution supports deployment only"
                elif expected_state == "reserved" and execution["github_run_id"] is not None:
                    denial = "Local deployment cannot have a GitHub run"
                elif expected_state == "verifying" and execution["github_run_id"] is None:
                    denial = "Workflow-backed deployment requires a recorded GitHub run"
            if denial is None and execution is not None and execution["action"] == "rollback":
                sandbox = db.execute(
                    "SELECT deployed_sha, revision FROM sandbox WHERE environment = ?",
                    (execution["environment"],),
                ).fetchone()
                previous = db.execute(
                    """SELECT commit_sha FROM (
                         SELECT approvals.commit_sha, executions.sandbox_revision AS revision FROM executions
                         JOIN approvals ON approvals.id = executions.approval_id
                         WHERE approvals.environment = ? AND executions.state = 'verified_success'
                           AND executions.execution_mode = 'local' AND executions.sandbox_revision < ?
                         UNION ALL
                         SELECT commit_sha, revision FROM sandbox_baselines WHERE environment = ? AND revision < ?
                       ) ORDER BY revision DESC LIMIT 1""",
                    (execution["environment"], expected_revision, execution["environment"], expected_revision),
                ).fetchone()
                if (
                    sandbox is None or sandbox["revision"] != expected_revision or previous is None
                    or previous["commit_sha"] != execution["commit_sha"]
                    or sandbox["deployed_sha"] == execution["commit_sha"]
                ):
                    denial = "Rollback target is not the previous verified local state"
            if denial is None and execution is not None:
                updated = db.execute(
                    """UPDATE sandbox SET deployed_sha = ?, health_status = 'unverified', revision = revision + 1
                       WHERE environment = ? AND revision = ?""",
                    (execution["commit_sha"], execution["environment"], expected_revision),
                )
                if updated.rowcount != 1:
                    denial = "Sandbox missing or revision changed"
            if denial is not None:
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, f"execution:{execution_id}", "sandbox_application_denied", "{}", denial),
                )
            elif execution is not None:
                db.execute(
                    """UPDATE executions SET state = 'sandbox_applied', actual_sha = ?,
                              sandbox_revision = ?, execution_mode = ? WHERE id = ?""",
                    (execution["commit_sha"], expected_revision + 1, "local", execution_id),
                )
                evidence = json.dumps({
                    "execution_id": execution_id, "environment": execution["environment"],
                    "sha": execution["commit_sha"], "revision": expected_revision + 1,
                    "github_run_id": execution["github_run_id"],
                })
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(execution["recommendation_id"]),
                     "local_sandbox_applied", evidence, "unverified"),
                )
                if execution["action"] == "rollback":
                    db.execute(
                        """UPDATE capabilities SET current_level = 3, version = version + 1,
                                  downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                           WHERE action = 'rollback'"""
                    )
                    db.execute(
                        "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                        ("system", str(execution["recommendation_id"]), "capability_demoted", evidence, "L3"),
                    )
                    # LORM: вызванный откат — причина немедленного понижения и для деплоя,
                    # результат которого пришлось отменить. Старые одобрения деплоя
                    # становятся непригодными из-за смены версии.
                    db.execute(
                        """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                                  downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                           WHERE action = 'deploy'"""
                    )
                    deploy_evidence = json.dumps({**json.loads(evidence), "capability": "deploy", "reason": "undo_invoked"})
                    db.execute(
                        "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                        ("system", str(execution["recommendation_id"]), "capability_demoted", deploy_evidence, "L3"),
                    )
        if denial is not None:
            raise AuthorizationDenied(denial)

    def verify_local_sandbox(
        self, execution_id: int, actor: str, session_hash: str,
        snapshot: "Snapshot", expected_revision: int,
    ) -> str:
        if type(expected_revision) is not int or expected_revision <= 0:
            raise ValueError("Invalid sandbox revision")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                """SELECT executions.state, executions.execution_mode, approvals.action
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""", (execution_id,),
            ).fetchone()
            if (
                current is None or current["state"] != "sandbox_applied"
                or current["execution_mode"] != "local"
            ):
                raise DecisionConflict("Execution is not an applied local operation")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, "sandbox_applied",
                rollback_already_demoted=current["action"] == "rollback",
            )
            if (
                execution is None or execution["state"] != "sandbox_applied"
                or execution["action"] not in {"deploy", "rollback"}
            ):
                raise DecisionConflict("Execution is not an applied local deployment")
            sandbox = db.execute(
                "SELECT deployed_sha, health_status, revision FROM sandbox WHERE environment = ?",
                (execution["environment"],),
            ).fetchone()
            if denial is None and (
                sandbox is None or sandbox["deployed_sha"] != execution["commit_sha"]
                or execution["actual_sha"] != execution["commit_sha"]
                or execution["sandbox_revision"] != expected_revision
                or sandbox["health_status"] != "unverified" or sandbox["revision"] != expected_revision
            ):
                denial = "Sandbox state does not match the applied deployment"
            if denial is not None:
                self._record_incident(db, execution_id, "incident", denial)
                return "incident"
            db.execute(
                "UPDATE sandbox SET health_status = 'healthy' WHERE environment = ?",
                (execution["environment"],),
            )
            db.execute(
                "UPDATE executions SET state = 'verified_success', outcome = 'local state verified' WHERE id = ?",
                (execution_id,),
            )
            evidence = json.dumps({
                "execution_id": execution_id, "environment": execution["environment"],
                "sha": execution["commit_sha"], "revision": expected_revision,
                "snapshot_fingerprint": snapshot.fingerprint, "observed_at": snapshot.observed_at,
            })
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(execution["recommendation_id"]), "local_sandbox_verified",
                 evidence, "verified_success"),
            )
            return "verified_success"

    def record_dispatch_run(self, execution_id: int, run_id: int) -> None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("Invalid GitHub workflow run ID")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution = db.execute(
                """SELECT executions.state, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if execution is None or execution["state"] != "dispatching":
                raise AuthorizationDenied("Execution is not awaiting a dispatch result")
            db.execute(
                "UPDATE executions SET state = 'running', github_run_id = ? WHERE id = ?",
                (run_id, execution_id),
            )
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(execution["recommendation_id"]), "dispatch_accepted",
                 json.dumps({"execution_id": execution_id, "github_run_id": run_id}), "running"),
            )

    def mark_workflow_verified(
        self, execution_id: int, actor: str, session_hash: str, snapshot: "Snapshot"
    ) -> None:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, "running"
            )
            if denial is None and (
                execution is None or execution["github_run_id"] is None or execution["action"] != "deploy"
            ):
                denial = "Workflow run is missing"
            if denial is not None:
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, f"execution:{execution_id}", "workflow_verification_denied", "{}", denial),
                )
            elif execution is not None:
                db.execute("UPDATE executions SET state = 'verifying' WHERE id = ?", (execution_id,))
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    ("system", str(execution["recommendation_id"]), "workflow_verified",
                     json.dumps({"execution_id": execution_id, "github_run_id": execution["github_run_id"]}),
                     "verified"),
                )
        if denial is not None:
            raise AuthorizationDenied(denial)

    def approve_workflow_gate(
        self, execution_id: int, actor: str, session_hash: str, snapshot: "Snapshot",
        *, now: int | None = None,
    ) -> None:
        """Record the gatekeeper's approval of the paused workflow run (feature 006, R2).

        Runs the same authorization checks as every other step, then sets
        gate_approved_at once. Called again while the deployment still waits in
        GitHub (the earlier approval did not reach it), it only rechecks.
        The caller sends the approval to GitHub only after this succeeds.
        """
        reject_agent_actor(actor)
        approved_at = int(time.time()) if now is None else now
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, "running"
            )
            if denial is None and (
                execution is None or execution["github_run_id"] is None or execution["action"] != "deploy"
            ):
                denial = "Workflow run is missing"
            if denial is not None:
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, f"execution:{execution_id}", "workflow_gate_denied", "{}", denial),
                )
            elif execution is not None:
                updated = db.execute(
                    "UPDATE executions SET gate_approved_at = ? WHERE id = ? AND gate_approved_at IS NULL",
                    (approved_at, execution_id),
                ).rowcount
                if updated:
                    db.execute(
                        "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                        (actor, str(execution["recommendation_id"]), "workflow_gate_approved",
                         json.dumps({"execution_id": execution_id, "github_run_id": execution["github_run_id"]}),
                         "approved"),
                    )
        if denial is not None:
            raise AuthorizationDenied(denial)

    def reject_workflow_gate(self, execution_id: int, reason: str) -> None:
        """The paused run did not pass the gate: nothing ran, so no level changes (feature 006, R4)."""
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Invalid gate rejection reason")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution = db.execute(
                """SELECT executions.state, executions.github_run_id, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if execution is None or execution["state"] != "running":
                raise DecisionConflict("Execution is not waiting at the workflow gate")
            db.execute("UPDATE executions SET state = 'blocked', outcome = ? WHERE id = ?", (reason, execution_id))
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(execution["recommendation_id"]), "workflow_gate_rejected",
                 json.dumps({"execution_id": execution_id, "github_run_id": execution["github_run_id"],
                             "reason": reason}),
                 "blocked"),
            )

    def record_incident(
        self, execution_id: int, outcome: str, reason: str, *, timed_out: bool = False,
    ) -> None:
        if outcome not in {"failed", "unverifiable", "incident", "dispatch_unknown"}:
            raise ValueError("Invalid incident outcome")
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Invalid incident reason")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            if timed_out:
                row = db.execute(
                    """SELECT approvals.recommendation_id, executions.dispatched_at, executions.deadline_at
                       FROM executions JOIN approvals ON approvals.id = executions.approval_id
                       WHERE executions.id = ?""",
                    (execution_id,),
                ).fetchone()
                if row is None:
                    raise LookupError("Execution not found")
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    ("system", str(row["recommendation_id"]), "workflow_timed_out",
                     json.dumps({"execution_id": execution_id, "dispatched_at": row["dispatched_at"],
                                 "deadline_at": row["deadline_at"]}),
                     outcome),
                )
            self._record_incident(db, execution_id, outcome, reason)

    def _record_incident(
        self, db: sqlite3.Connection, execution_id: int, outcome: str, reason: str
    ) -> None:
        execution = db.execute(
            """SELECT executions.state, approvals.action, approvals.recommendation_id,
                      approvals.commit_sha, approvals.environment
               FROM executions JOIN approvals ON approvals.id = executions.approval_id
               WHERE executions.id = ?""",
            (execution_id,),
        ).fetchone()
        if execution is None:
            raise LookupError("Execution not found")
        if execution["state"] not in {"reserved", "dispatching", "running", "verifying", "sandbox_applied"}:
            raise DecisionConflict("Execution cannot transition to an incident")
        db.execute(
            "UPDATE executions SET state = ?, outcome = ? WHERE id = ?",
            (outcome, reason, execution_id),
        )
        db.execute(
            """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                      downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
               WHERE action = ?""",
            (execution["action"],),
        )
        evidence = json.dumps({
            "execution_id": execution_id, "action": execution["action"],
            "commit_sha": execution["commit_sha"], "environment": execution["environment"],
            "reason": reason,
        })
        level = db.execute(
            "SELECT current_level FROM capabilities WHERE action = ?", (execution["action"],)
        ).fetchone()["current_level"]
        for event, result in (("execution_incident", outcome), ("capability_demoted", f"L{level}")):
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(execution["recommendation_id"]), event, evidence, result),
            )

    def resolve_execution(self, execution_id: int, actor: str, session_hash: str, reason: str) -> dict:
        reject_agent_actor(actor)
        if not reason.strip() or len(reason) > 500:
            raise ValueError("A review reason is required")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            if active is None:
                raise PermissionError("Operator session is no longer active")
            execution = db.execute(
                """SELECT executions.state, approvals.action, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if execution is None:
                raise LookupError("Execution not found")
            if execution["state"] not in UNRESOLVED_STATES:
                raise DecisionConflict("Execution does not require review")
            db.execute("UPDATE executions SET state = 'reviewed' WHERE id = ?", (execution_id,))
            db.execute(
                """UPDATE capabilities SET current_level = MIN(current_level, 3), version = version + 1,
                          downgraded_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                   WHERE action = ?""",
                (execution["action"],),
            )
            level = db.execute(
                "SELECT current_level FROM capabilities WHERE action = ?", (execution["action"],)
            ).fetchone()["current_level"]
            evidence = json.dumps({
                "execution_id": execution_id, "previous_state": execution["state"], "reason": reason,
            })
            for event, result in (("execution_reviewed", "reviewed"), ("capability_demoted", f"L{level}")):
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(execution["recommendation_id"]), event, evidence, result),
                )
            return {"id": execution_id, "state": "reviewed"}

    def session_active(self, name: str | None, session_hash: str | None, now: int | None = None) -> bool:
        if not name or not session_hash:
            return False
        with self.connect() as db:
            return db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, name, int(time.time()) if now is None else now),
            ).fetchone() is not None

    def get_tracked_execution(self, execution_id: int) -> dict | None:
        """Execution fields the workflow tracker needs.

        tracking_actor/tracking_session_hash name the session that carries the
        operation: the confirming operator once one confirmed it, else the launcher.
        """
        with self.connect() as db:
            row = db.execute(
                """SELECT executions.id, executions.state, executions.github_run_id,
                          executions.sandbox_revision, executions.deadline_at, executions.launched_by,
                          executions.launch_session_hash, executions.gate_approved_at,
                          COALESCE(executions.confirmed_by, executions.launched_by) AS tracking_actor,
                          CASE WHEN executions.confirmed_by IS NULL THEN executions.launch_session_hash
                               ELSE executions.confirm_session_hash END AS tracking_session_hash,
                          approvals.commit_sha, approvals.environment
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            return dict(row) if row else None

    def workflow_executions_to_track(self) -> list[int]:
        placeholders = ",".join("?" for _ in TRACKED_WORKFLOW_STATES)
        with self.connect() as db:
            return [row["id"] for row in db.execute(
                f"""SELECT id FROM executions WHERE github_run_id IS NOT NULL
                    AND state IN ({placeholders}) ORDER BY id""",
                TRACKED_WORKFLOW_STATES,
            )]

    def await_confirmation(self, execution_id: int, from_state: str) -> bool:
        """Park a workflow execution whose launching session is gone (feature 004).

        Nothing is applied and no level changes; an operator confirms later.
        Returns False if the execution already left from_state.
        """
        if from_state not in TRACKED_WORKFLOW_STATES:
            raise ValueError("Invalid state to await confirmation from")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT approvals.recommendation_id FROM executions
                   JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ? AND executions.state = ?""",
                (execution_id, from_state),
            ).fetchone()
            if row is None:
                return False
            db.execute(
                "UPDATE executions SET state = 'awaiting_confirmation', resume_state = ? WHERE id = ?",
                (from_state, execution_id),
            )
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                ("system", str(row["recommendation_id"]), "execution_awaiting_confirmation",
                 json.dumps({"execution_id": execution_id, "resume_state": from_state,
                             "reason": "Launching operator session is no longer active"}),
                 "awaiting_confirmation"),
            )
            return True

    def confirm_execution(self, execution_id: int, actor: str, session_hash: str) -> str:
        """An operator resumes a parked execution; every later step rechecks authorization."""
        reject_agent_actor(actor)
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            if active is None:
                raise PermissionError("Operator session is no longer active")
            row = db.execute(
                """SELECT executions.state, executions.resume_state, approvals.recommendation_id
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            if row is None:
                raise LookupError("Execution not found")
            if row["state"] != "awaiting_confirmation" or row["resume_state"] not in TRACKED_WORKFLOW_STATES:
                raise DecisionConflict("Execution is not awaiting confirmation")
            db.execute(
                # The confirming session now carries the operation: with the environment
                # gate (feature 006) the job still runs after this step.
                """UPDATE executions SET state = ?, resume_state = NULL,
                          confirmed_by = ?, confirm_session_hash = ? WHERE id = ?""",
                (row["resume_state"], actor, session_hash, execution_id),
            )
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                (actor, str(row["recommendation_id"]), "execution_confirmed",
                 json.dumps({"execution_id": execution_id, "resume_state": row["resume_state"]}),
                 row["resume_state"]),
            )
            return row["resume_state"]

    def recover_workflow_executions(self, timeout: int) -> dict:
        """Startup recovery (feature 004, research R9).

        A dispatch without a recorded run may or may not have reached GitHub: it
        becomes dispatch_unknown and is never repeated. Tracked executions get a
        deadline if they predate it, and a resume event; the tracker then advances
        them as usual.
        """
        unknown, resumed = [], []
        placeholders = ",".join("?" for _ in TRACKED_WORKFLOW_STATES)
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            for row in db.execute(
                "SELECT id FROM executions WHERE state = 'dispatching' AND github_run_id IS NULL ORDER BY id"
            ).fetchall():
                self._record_incident(
                    db, row["id"], "dispatch_unknown",
                    "Application restarted before the workflow run was recorded",
                )
                unknown.append(row["id"])
            db.execute(
                f"""UPDATE executions SET deadline_at = CAST(strftime('%s', timestamp) AS INTEGER) + ?
                    WHERE deadline_at IS NULL AND github_run_id IS NOT NULL AND state IN ({placeholders})""",
                (timeout, *TRACKED_WORKFLOW_STATES),
            )
            for row in db.execute(
                f"""SELECT id, state FROM executions
                    WHERE github_run_id IS NOT NULL AND state IN ({placeholders}) ORDER BY id""",
                TRACKED_WORKFLOW_STATES,
            ).fetchall():
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    ("system", f"execution:{row['id']}", "workflow_tracking_resumed",
                     json.dumps({"execution_id": row["id"]}), row["state"]),
                )
                resumed.append(row["id"])
        return {"dispatch_unknown": unknown, "resumed": resumed}

    def promote_capability(
        self, *, action: str, actor: str, session_hash: str, reviewed_ids: list[int],
        min_count: int, min_period_seconds: int, reason: str, confirmations: dict[str, bool],
    ) -> dict:
        reject_agent_actor(actor)
        expected_confirmations = {"diagnoses", "risks", "approval", "bounds", "rollback"}
        if (
            action not in {"deploy", "rollback"} or min_count < 2 or min_period_seconds <= 0
            or not reason.strip() or len(reason) > 500 or not reviewed_ids
            or len(set(reviewed_ids)) != len(reviewed_ids)
            or set(confirmations) != expected_confirmations
            or any(value is not True for value in confirmations.values())
        ):
            raise DecisionConflict("Promotion requirements or human confirmations are incomplete")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            thresholds = db.execute(
                "SELECT min_count, min_period_seconds FROM promotion_policy WHERE id = 1"
            ).fetchone()
            if thresholds is None or tuple(thresholds) != (min_count, min_period_seconds):
                raise DecisionConflict("Promotion policy is missing or has changed")
            active = db.execute(
                """SELECT 1 FROM sessions JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND operators.name = ?
                   AND operators.active = 1 AND sessions.expires_at > ?""",
                (session_hash, actor, int(time.time())),
            ).fetchone()
            capability = db.execute(
                "SELECT current_level, version, downgraded_at FROM capabilities WHERE action = ?", (action,)
            ).fetchone()
            if active is None:
                raise PermissionError("Operator session is no longer active")
            if capability is None or capability["current_level"] != 3:
                raise DecisionConflict("Only an L3 capability can be promoted to L4")
            if db.execute("SELECT 1 FROM sandbox_baselines").fetchone() is None:
                raise DecisionConflict("A verified sandbox baseline is required")
            if db.execute(
                "SELECT 1 FROM executions WHERE state IN " + UNRESOLVED_STATES_SQL + " LIMIT 1"
            ).fetchone():
                raise DecisionConflict("An unresolved execution requires review")
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            rows = db.execute(
                """SELECT recommendations.id, recommendations.recommendation_json, recommendations.origin,
                          observation_snapshots.snapshot_json, audit_events.timestamp
                   FROM recommendations JOIN observation_snapshots
                     ON observation_snapshots.id = recommendations.snapshot_id
                   JOIN audit_events ON audit_events.action_id = CAST(recommendations.id AS TEXT)
                     AND audit_events.type = 'analysis_created'"""
            ).fetchall()
            cutoff = (
                datetime.fromisoformat(capability["downgraded_at"].replace("Z", "+00:00"))
                if capability["downgraded_at"] else None
            )
            now = datetime.now(timezone.utc)
            eligible = []
            for row in rows:
                snapshot = json.loads(row["snapshot_json"])
                recommendation = json.loads(row["recommendation_json"])
                timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                if timestamp.tzinfo is None:
                    raise DecisionConflict("Recommendation history has an invalid timestamp")
                if (
                    (cutoff is None or timestamp > cutoff) and timestamp <= now
                    # Рекомендации агента засчитываются только при явном выборе человеком.
                    and (row["origin"] != "agent" or row["id"] in reviewed_ids)
                    and recommendation.get("subject_action", "deploy") == action
                    and json.dumps(snapshot["required_checks"], sort_keys=True, separators=(",", ":"))
                    == policy["checks_json"]
                ):
                    eligible.append((row["id"], timestamp))
            eligible.sort(key=lambda item: item[1])
            if (
                len(eligible) < min_count or not set(reviewed_ids).issubset({item[0] for item in eligible})
                or (eligible[-1][1] - eligible[0][1]).total_seconds() < min_period_seconds
            ):
                raise DecisionConflict("Insufficient new recommendation history or unverified review sample")
            db.execute(
                "UPDATE capabilities SET current_level = 4, version = version + 1 WHERE action = ?", (action,)
            )
            evidence = json.dumps({
                "action": action, "reviewed_recommendation_ids": reviewed_ids,
                "history_count": len(eligible), "minimum_period_seconds": min_period_seconds,
                "confirmations": confirmations, "reason": reason,
            })
            db.execute(
                "INSERT INTO audit_events (actor, type, evidence, result) VALUES (?, ?, ?, ?)",
                (actor, "capability_promoted", evidence, "L4"),
            )
            return {"action": action, "current_level": 4, "version": capability["version"] + 1}

    def create_session(self, name: str, session_hash: str, csrf_hash: str, expires_at: int) -> None:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            operator = db.execute(
                "SELECT active FROM operators WHERE name = ?", (name,)
            ).fetchone()
            if operator is None or not operator["active"]:
                raise PermissionError("Operator is inactive or missing")
            db.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                (session_hash, name, csrf_hash, expires_at),
            )
            self._audit(db, name, "session_created", "success")

    def get_session(self, session_hash: str, now: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT operators.name, sessions.csrf_hash FROM sessions
                   JOIN operators ON operators.name = sessions.operator_name
                   WHERE sessions.token_hash = ? AND sessions.expires_at > ?
                   AND operators.active = 1""",
                (session_hash, now),
            ).fetchone()
            return dict(row) if row else None

    def delete_session(self, session_hash: str, name: str) -> None:
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM sessions WHERE token_hash = ?", (session_hash,))
            self._audit(db, name, "session_closed", "success")
