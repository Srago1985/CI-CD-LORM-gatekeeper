import json
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from gatekeeper.authorization import AuthorizationDenied

if TYPE_CHECKING:
    from gatekeeper.analysis import Recommendation
    from gatekeeper.config import Settings
    from gatekeeper.github_client import Snapshot


class DecisionConflict(ValueError):
    pass


class Storage:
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
                    actual_sha TEXT, outcome TEXT,
                    timestamp TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
                );
                """
            )
            with db:
                db.execute("BEGIN IMMEDIATE")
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

    def record_context(self, repository: str, commit_sha: str, environment: str, actor: str) -> int:
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ValueError("A full lowercase commit SHA is required")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            scope = db.execute("SELECT repository, environment FROM project_scope WHERE id = 1").fetchone()
            if scope is None or repository != scope["repository"] or environment != scope["environment"]:
                raise DecisionConflict("Release context does not match the configured scope")
            db.execute(
                "INSERT OR IGNORE INTO release_contexts (repository, commit_sha, environment) "
                "VALUES (?, ?, ?)",
                (repository, commit_sha, environment),
            )
            row = db.execute(
                "SELECT id FROM release_contexts WHERE repository = ? "
                "AND commit_sha = ? AND environment = ?",
                (repository, commit_sha, environment),
            ).fetchone()
            db.execute(
                "INSERT INTO audit_events (actor, action_id, type, evidence, result) "
                "VALUES (?, ?, 'context_recorded', ?, 'success')",
                (actor, str(row["id"]), f"{repository} {commit_sha} {environment}"),
            )
            return row["id"]

    def update_sandbox(
        self, environment: str, commit_sha: str, health: str, expected_revision: int, actor: str
    ) -> int:
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ValueError("A full lowercase commit SHA is required")
        if health not in {"healthy", "unhealthy"}:
            raise ValueError("Invalid sandbox health")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                """UPDATE sandbox SET deployed_sha = ?, health_status = ?, revision = revision + 1
                   WHERE environment = ? AND revision = ?""",
                (commit_sha, health, environment, expected_revision),
            )
            if result.rowcount != 1:
                raise ValueError("Sandbox missing or revision changed")
            db.execute(
                "INSERT INTO audit_events (actor, type, evidence, result) VALUES (?, ?, ?, ?)",
                (
                    actor,
                    "sandbox_updated",
                    json.dumps({"environment": environment, "sha": commit_sha, "revision": expected_revision + 1}),
                    health,
                ),
            )
            return expected_revision + 1

    def save_analysis(self, snapshot: "Snapshot", recommendation: "Recommendation", actor: str) -> dict:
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
                "INSERT INTO recommendations (snapshot_id, recommendation_json) VALUES (?, ?)",
                (snapshot_id, recommendation_json),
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
        }

    def get_analysis(self, recommendation_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT recommendations.id AS recommendation_id, observation_snapshots.id AS snapshot_id,
                          recommendations.recommendation_json, observation_snapshots.snapshot_json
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
            }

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
                events.append(event)
            return {"events": events, "next_after_id": events[-1]["id"] if has_more else None}

    def record_decision(
        self, recommendation_id: int, actor: str, session_hash: str, *,
        decision: str, action: str, commit_sha: str, environment: str, fingerprint: str,
    ) -> dict:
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
        self, approval_id: int, actor: str, session_hash: str, snapshot: "Snapshot"
    ) -> int:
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
                "SELECT 1 FROM executions WHERE state IN "
                "('reserved', 'dispatching', 'running', 'verifying', 'sandbox_applied', "
                "'dispatch_unknown', 'unverifiable', 'incident') LIMIT 1"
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
                          executions.timestamp, approvals.recommendation_id, approvals.action,
                          approvals.commit_sha, approvals.environment, approvals.operator_name
                   FROM executions JOIN approvals ON approvals.id = executions.approval_id
                   WHERE executions.id = ?""",
                (execution_id,),
            ).fetchone()
            return dict(row) if row else None

    def _check_execution_authorization(
        self, db: sqlite3.Connection, execution_id: int, actor: str,
        session_hash: str, snapshot: "Snapshot", expected_state: str,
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
            """SELECT executions.state, executions.github_run_id,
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
            or not execution["consumed"] or execution["current_level"] != 4
            or execution["current_version"] != execution["capability_version"]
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
        self, execution_id: int, actor: str, session_hash: str, snapshot: "Snapshot"
    ) -> None:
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
                db.execute("UPDATE executions SET state = 'dispatching' WHERE id = ?", (execution_id,))
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(execution["recommendation_id"]), "dispatch_started",
                     json.dumps({"execution_id": execution_id}), "dispatching"),
                )
        if denial is not None:
            raise AuthorizationDenied(denial)

    def apply_sandbox_for_execution(
        self, execution_id: int, actor: str, session_hash: str,
        snapshot: "Snapshot", expected_revision: int,
    ) -> None:
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("Invalid sandbox revision")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            execution, denial = self._check_execution_authorization(
                db, execution_id, actor, session_hash, snapshot, "verifying"
            )
            if denial is None:
                if execution is None:
                    raise RuntimeError("Authorized execution is missing")
                if execution["action"] != "deploy" or execution["github_run_id"] is None:
                    denial = "Only a deployment with a recorded run can update the sandbox"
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
                    "UPDATE executions SET state = 'sandbox_applied', actual_sha = ? WHERE id = ?",
                    (execution["commit_sha"], execution_id),
                )
                evidence = json.dumps({
                    "execution_id": execution_id, "environment": execution["environment"],
                    "sha": execution["commit_sha"], "revision": expected_revision + 1,
                    "github_run_id": execution["github_run_id"],
                })
                db.execute(
                    "INSERT INTO audit_events (actor, action_id, type, evidence, result) VALUES (?, ?, ?, ?, ?)",
                    (actor, str(execution["recommendation_id"]), "sandbox_applied", evidence, "unverified"),
                )
        if denial is not None:
            raise AuthorizationDenied(denial)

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

    def record_incident(self, execution_id: int, outcome: str, reason: str) -> None:
        if outcome not in {"failed", "unverifiable", "incident", "dispatch_unknown"}:
            raise ValueError("Invalid incident outcome")
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Invalid incident reason")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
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
            if execution["state"] not in {
                "reserved", "dispatching", "running", "verifying", "sandbox_applied",
                "dispatch_unknown", "unverifiable", "incident",
            }:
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

    def promote_capability(
        self, *, action: str, actor: str, session_hash: str, reviewed_ids: list[int],
        min_count: int, min_period_seconds: int, reason: str, confirmations: dict[str, bool],
    ) -> dict:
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
            if db.execute(
                "SELECT 1 FROM executions WHERE state IN "
                "('reserved', 'dispatching', 'running', 'verifying', 'sandbox_applied', "
                "'dispatch_unknown', 'unverifiable', 'incident') LIMIT 1"
            ).fetchone():
                raise DecisionConflict("An unresolved execution requires review")
            policy = db.execute("SELECT checks_json FROM project_policy WHERE id = 1").fetchone()
            rows = db.execute(
                """SELECT recommendations.id, recommendations.recommendation_json,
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
