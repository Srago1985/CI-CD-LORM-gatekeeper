import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# User id of github-actions[bot], the creator of statuses posted with GITHUB_TOKEN.
GITHUB_ACTIONS_BOT_ID = 41898282

@dataclass(frozen=True)
class Settings:
    database: Path
    repository: str
    environment: str
    required_checks: tuple[dict[str, Any], ...]
    github_token: str = field(repr=False)
    operator_name: str
    operator_password: str = field(repr=False)
    github_timeout: float = 10.0
    llm_model: str | None = None
    llm_port: int = 11434
    llm_timeout: float = 30.0
    workflow_ref: str | None = None
    workflow_sha: str | None = None
    workflow_dispatch_enabled: bool = False
    initial_sha: str | None = None
    promotion_min_count: int | None = None
    promotion_min_period_seconds: int | None = None
    workflow_timeout: int = 1800
    workflow_poll_seconds: int = 5
    agent_enabled: bool = False
    agent_branch: str = "main"
    agent_poll_seconds: int = 30
    agent_max_steps: int = 8
    agent_task_timeout: int = 300
    agent_max_log_bytes: int = 65536
    agent_evidence_failure_limit: int = 3
    # Feature 005: set only by gatekeeper.demo, never read from the environment.
    demo: bool = False

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", self.repository):
            raise ValueError("GK_REPOSITORY must be an owner/repository identifier")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.environment):
            raise ValueError("GK_ENVIRONMENT must name a training environment")
        if self.environment.lower() in {"prod", "production"}:
            raise ValueError("Production environments are not supported")
        if not self.github_token or not self.operator_name or len(self.operator_password) < 12:
            raise ValueError("A GitHub token, operator and password of at least 12 characters are required")
        if not 0 < self.github_timeout <= 120:
            raise ValueError("GK_GITHUB_TIMEOUT must be between 0 and 120 seconds")
        if self.llm_model is not None and not re.fullmatch(r"[A-Za-z0-9._:/-]+", self.llm_model):
            raise ValueError("GK_LLM_MODEL is invalid")
        if not 1 <= self.llm_port <= 65535:
            raise ValueError("GK_LLM_PORT is invalid")
        if not 0 < self.llm_timeout <= 600:
            raise ValueError("GK_LLM_TIMEOUT must be between 0 and 600 seconds")
        if (self.workflow_ref is None) != (self.workflow_sha is None):
            raise ValueError("GK_WORKFLOW_REF and GK_WORKFLOW_SHA must be configured together")
        if self.workflow_ref is not None and (
            not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_./-]*", self.workflow_ref)
            or ".." in self.workflow_ref or "//" in self.workflow_ref
        ):
            raise ValueError("GK_WORKFLOW_REF is invalid")
        if self.workflow_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", self.workflow_sha):
            raise ValueError("GK_WORKFLOW_SHA must be a full lowercase commit SHA")
        if self.workflow_dispatch_enabled:
            if (
                self.workflow_ref is None or self.workflow_sha is None
                or not re.fullmatch(r"refs/tags/[A-Za-z0-9][A-Za-z0-9._-]*", self.workflow_ref)
                or self.workflow_ref.endswith((".", ".lock"))
            ):
                raise ValueError("Enabled workflow dispatch requires a qualified tag and trusted workflow SHA")
        if self.initial_sha is not None and not re.fullmatch(r"[0-9a-f]{40}", self.initial_sha):
            raise ValueError("GK_INITIAL_SHA must be a full lowercase commit SHA")
        if (self.promotion_min_count is None) != (self.promotion_min_period_seconds is None):
            raise ValueError("Both promotion thresholds must be configured together")
        if self.promotion_min_count is not None and self.promotion_min_count < 2:
            raise ValueError("GK_PROMOTION_MIN_COUNT must be at least 2")
        if self.promotion_min_period_seconds is not None and self.promotion_min_period_seconds <= 0:
            raise ValueError("GK_PROMOTION_MIN_PERIOD_SECONDS must be positive")
        if not 60 <= self.workflow_timeout <= 21600:
            raise ValueError("GK_WORKFLOW_TIMEOUT must be between 60 and 21600 seconds")
        if not 2 <= self.workflow_poll_seconds <= 60:
            raise ValueError("GK_WORKFLOW_POLL_SECONDS must be between 2 and 60 seconds")
        if self.agent_enabled and self.llm_model is None:
            raise ValueError("GK_AGENT_ENABLED requires GK_LLM_MODEL")
        if not re.fullmatch(r"[A-Za-z0-9_.-][A-Za-z0-9_./-]*", self.agent_branch) or ".." in self.agent_branch:
            raise ValueError("GK_AGENT_BRANCH is invalid")
        if not 10 <= self.agent_poll_seconds <= 3600:
            raise ValueError("GK_AGENT_POLL_SECONDS must be between 10 and 3600")
        if not 1 <= self.agent_max_steps <= 20:
            raise ValueError("GK_AGENT_MAX_STEPS must be between 1 and 20")
        if not 1 <= self.agent_task_timeout <= 1800:
            raise ValueError("GK_AGENT_TASK_TIMEOUT must be between 1 and 1800 seconds")
        if not 1024 <= self.agent_max_log_bytes <= 1_048_576:
            raise ValueError("GK_AGENT_MAX_LOG_BYTES must be between 1024 and 1048576")
        if not 1 <= self.agent_evidence_failure_limit <= 20:
            raise ValueError("GK_AGENT_EVIDENCE_FAILURE_LIMIT must be between 1 and 20")
        if not self.required_checks:
            raise ValueError("GK_REQUIRED_CHECKS must include at least one trusted check")
        identities = set()
        for check in self.required_checks:
            base = {"name", "kind", "source_id"}
            if not isinstance(check, dict) or not base <= set(check) <= base | {"workflow_id"}:
                raise ValueError("Each required check must contain name, kind and source_id")
            name, kind, source_id = check["name"], check["kind"], check["source_id"]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Required check name must be nonempty")
            if kind not in {"check_run", "status"}:
                raise ValueError("Required check kind must be check_run or status")
            if type(source_id) is not int or source_id <= 0:
                raise ValueError("Required check source_id must be a positive numeric GitHub ID")
            if "workflow_id" in check:
                workflow_id = check["workflow_id"]
                if kind != "status":
                    raise ValueError("Required check workflow_id is allowed only for status checks")
                if type(workflow_id) is not int or workflow_id <= 0:
                    raise ValueError("Required check workflow_id must be a positive numeric GitHub ID")
            elif kind == "status" and source_id == GITHUB_ACTIONS_BOT_ID:
                # A status posted by GITHUB_TOKEN comes from some workflow: without
                # knowing which one, a rerun could silently supersede it.
                raise ValueError("A status from GitHub Actions requires workflow_id")
            identity = (name, kind, source_id)
            if identity in identities:
                raise ValueError("Duplicate required check")
            identities.add(identity)

    @classmethod
    def from_env(cls):
        def required(name: str) -> str:
            value = os.environ.get(name, "")
            if not value:
                raise ValueError(f"{name} is required")
            return value

        try:
            checks = json.loads(required("GK_REQUIRED_CHECKS"))
        except json.JSONDecodeError as exc:
            raise ValueError("GK_REQUIRED_CHECKS must be a JSON array") from exc
        if not isinstance(checks, list):
            raise ValueError("GK_REQUIRED_CHECKS must be a JSON array")
        workflow_dispatch_enabled = os.environ.get("GK_WORKFLOW_DISPATCH_ENABLED", "false").lower()
        if workflow_dispatch_enabled not in {"true", "false"}:
            raise ValueError("GK_WORKFLOW_DISPATCH_ENABLED must be true or false")
        agent_enabled = os.environ.get("GK_AGENT_ENABLED", "false").lower()
        if agent_enabled not in {"true", "false"}:
            raise ValueError("GK_AGENT_ENABLED must be true or false")
        return cls(
            database=Path(required("GK_DATABASE")),
            repository=required("GK_REPOSITORY"),
            environment=required("GK_ENVIRONMENT"),
            required_checks=tuple(checks),
            github_token=required("GK_GITHUB_TOKEN"),
            operator_name=required("GK_OPERATOR"),
            operator_password=required("GK_OPERATOR_PASSWORD"),
            github_timeout=float(os.environ.get("GK_GITHUB_TIMEOUT", "10")),
            llm_model=os.environ.get("GK_LLM_MODEL") or None,
            llm_port=int(os.environ.get("GK_LLM_PORT", "11434")),
            llm_timeout=float(os.environ.get("GK_LLM_TIMEOUT", "30")),
            workflow_ref=os.environ.get("GK_WORKFLOW_REF") or None,
            workflow_sha=os.environ.get("GK_WORKFLOW_SHA") or None,
            workflow_dispatch_enabled=workflow_dispatch_enabled == "true",
            initial_sha=os.environ.get("GK_INITIAL_SHA") or None,
            promotion_min_count=int(os.environ["GK_PROMOTION_MIN_COUNT"]) if os.environ.get("GK_PROMOTION_MIN_COUNT") else None,
            promotion_min_period_seconds=int(os.environ["GK_PROMOTION_MIN_PERIOD_SECONDS"]) if os.environ.get("GK_PROMOTION_MIN_PERIOD_SECONDS") else None,
            workflow_timeout=int(os.environ.get("GK_WORKFLOW_TIMEOUT", "1800")),
            workflow_poll_seconds=int(os.environ.get("GK_WORKFLOW_POLL_SECONDS", "5")),
            agent_enabled=agent_enabled == "true",
            agent_branch=os.environ.get("GK_AGENT_BRANCH") or "main",
            agent_poll_seconds=int(os.environ.get("GK_AGENT_POLL_SECONDS", "30")),
            agent_max_steps=int(os.environ.get("GK_AGENT_MAX_STEPS", "8")),
            agent_task_timeout=int(os.environ.get("GK_AGENT_TASK_TIMEOUT", "300")),
            agent_max_log_bytes=int(os.environ.get("GK_AGENT_MAX_LOG_BYTES", "65536")),
            agent_evidence_failure_limit=int(os.environ.get("GK_AGENT_EVIDENCE_FAILURE_LIMIT", "3")),
        )
