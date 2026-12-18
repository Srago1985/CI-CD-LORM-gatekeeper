"""Закрытый реестр инструментов агента (contracts/agent-tools.md).

В реестре по построению нет инструментов одобрения, исполнения, повышения,
разбора операций, инициализации симулятора, настроек и записи в GitHub.
Регистрация инструмента уровня выше L3 или класса ``execute`` — ошибка старта.
"""
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from gatekeeper.agent.evidence import verify_diagnosis
from gatekeeper.agent.store import AGENT_CAPABILITIES
from gatekeeper.analysis import LocalExplainer
from gatekeeper.config import Settings
from gatekeeper.github_client import GitHubAgentReader
from gatekeeper.storage import Storage

ALLOWED_EFFECTS = {"read", "annotate", "propose"}
MAX_AGENT_LEVEL = 3
SHA = r"^[0-9a-f]{40}$"


class ToolDenied(PermissionError):
    """A tool call violates task-scoped policy (unknown job ID, foreign audit event...)."""


@dataclass
class ToolContext:
    storage: Storage
    github: GitHubAgentReader
    settings: Settings
    explainer: LocalExplainer | None
    task: dict
    actor: str
    allowed_job_ids: set[int] = field(default_factory=set)
    allowed_audit_ids: set[int] = field(default_factory=set)
    logs: dict[int, str] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolResult:
    summary: str
    data: Any = None
    result_hash: str | None = None


@dataclass(frozen=True)
class Tool:
    name: str
    capability: Literal["observe", "diagnose", "propose"]
    min_level: int
    effect: str
    args_model: type[BaseModel]
    handler: Callable[[ToolContext, Any], ToolResult]
    description: str


class Registry:
    def __init__(self, tools: list[Tool]):
        names = set()
        for tool in tools:
            if tool.effect not in ALLOWED_EFFECTS:
                raise ValueError(f"Tool {tool.name} has a forbidden effect class {tool.effect!r}")
            if not 1 <= tool.min_level <= MAX_AGENT_LEVEL:
                raise ValueError(f"Tool {tool.name} requires a level above L{MAX_AGENT_LEVEL}")
            if tool.capability not in AGENT_CAPABILITIES or tool.min_level > AGENT_CAPABILITIES[tool.capability]:
                raise ValueError(f"Tool {tool.name} exceeds its capability level")
            if tool.name in names:
                raise ValueError(f"Duplicate tool {tool.name}")
            names.add(tool.name)
        self._tools = {tool.name: tool for tool in tools}

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def __iter__(self):
        return iter(self._tools.values())


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- read ---------------------------------------------------------------------
class ObserveArgs(_Args):
    commit_sha: str = Field(pattern=SHA)


def observe_ci(ctx: ToolContext, args: ObserveArgs) -> ToolResult:
    snapshot = ctx.github.observe(args.commit_sha, ctx.settings.required_checks)
    ctx.allowed_job_ids.update(item.check_id for item in snapshot.observations if item.check_id)
    observations = [
        {"name": item.name, "status": item.status, "conclusion": item.conclusion, "job_id": item.check_id}
        for item in snapshot.observations
    ]
    return ToolResult(json.dumps(observations, ensure_ascii=False), snapshot)


class JobLogArgs(_Args):
    job_id: int = Field(gt=0)


def fetch_job_logs(ctx: ToolContext, args: JobLogArgs) -> ToolResult:
    if args.job_id not in ctx.allowed_job_ids:
        raise ToolDenied("Job ID is not part of this task's CI snapshot")
    text = ctx.github.job_logs(args.job_id, ctx.settings.agent_max_log_bytes)
    ctx.logs[args.job_id] = text
    digest = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
    return ToolResult(text, text, digest)


class ExecutionArgs(_Args):
    execution_id: int = Field(gt=0)


def read_audit(ctx: ToolContext, args: ExecutionArgs) -> ToolResult:
    if args.execution_id != ctx.data.get("execution_id"):
        raise ToolDenied("Execution is not the subject of this task")
    events = ctx.storage.execution_audit_events(args.execution_id)
    ctx.allowed_audit_ids.update(event["id"] for event in events)
    return ToolResult(json.dumps(events, ensure_ascii=False)[:8000], events)


def find_dispatch_candidate(ctx: ToolContext, args: ExecutionArgs) -> ToolResult:
    execution = ctx.data.get("execution")
    if execution is None or args.execution_id != execution["id"]:
        raise ToolDenied("Execution is not the subject of this task")
    created_after = execution["timestamp"][:19] + "Z"
    title = f"Training operation {execution['id']} commit {execution['commit_sha']}"
    runs = ctx.github.list_workflow_runs("training-deploy.yml", created_after)
    candidates = [run for run in runs if run.get("display_title") == title]
    # Только сообщаем; привязку run к операции агент не записывает.
    return ToolResult(json.dumps(candidates, ensure_ascii=False), candidates)


# ---- annotate -----------------------------------------------------------------
class Failure(_Args):
    check: str = Field(max_length=200)
    job_id: int = Field(gt=0)
    category: Literal["code", "test_flaky_suspected", "infra", "config", "unknown"]
    summary: str = Field(max_length=1000)
    confidence: Literal["high", "medium", "low"]
    confidence_reason: str = Field(min_length=1, max_length=500)
    quotes: list[str] = Field(default_factory=list, max_length=10)
    suggested_next_step: str = Field(default="", max_length=500)


class DiagnosisArgs(_Args):
    recommendation_id: int = Field(gt=0)
    failures: list[Failure] = Field(min_length=1, max_length=20)
    uncertainty: str = Field(min_length=1, max_length=1000)


def record_diagnosis(ctx: ToolContext, args: DiagnosisArgs) -> ToolResult:
    if args.recommendation_id != ctx.data.get("recommendation_id"):
        raise ToolDenied("Recommendation is not the subject of this task")
    failures = [failure.model_dump() for failure in args.failures]
    if any(failure["job_id"] not in ctx.allowed_job_ids for failure in failures):
        raise ToolDenied("Diagnosis refers to a job outside this task's CI snapshot")
    checked, verified = verify_diagnosis(failures, ctx.logs)
    artifact_id = ctx.storage.add_agent_artifact(
        task_id=ctx.task["id"], kind="diagnosis", actor=ctx.actor, evidence_verified=verified,
        recommendation_id=args.recommendation_id,
        content={"failures": checked, "uncertainty": args.uncertainty, "model": ctx.task["model"]},
        evidence_failure_limit=ctx.settings.agent_evidence_failure_limit,
    )
    return ToolResult(
        json.dumps({"artifact_id": artifact_id, "evidence_verified": verified}),
        {"artifact_id": artifact_id, "evidence_verified": verified},
    )


class TimelineItem(_Args):
    audit_id: int = Field(gt=0)
    note: str = Field(max_length=500)


class IncidentArgs(_Args):
    execution_id: int = Field(gt=0)
    timeline: list[TimelineItem] = Field(default_factory=list, max_length=50)
    probable_cause: str = Field(max_length=1000)
    open_questions: list[str] = Field(default_factory=list, max_length=10)
    suggested_resolution_text: str = Field(max_length=500)


def draft_incident_review(ctx: ToolContext, args: IncidentArgs) -> ToolResult:
    if args.execution_id != ctx.data.get("execution_id"):
        raise ToolDenied("Execution is not the subject of this task")
    unknown = [item.audit_id for item in args.timeline if item.audit_id not in ctx.allowed_audit_ids]
    if unknown:
        raise ToolDenied(f"Timeline refers to audit events outside this execution: {unknown[:5]}")
    artifact_id = ctx.storage.add_agent_artifact(
        task_id=ctx.task["id"], kind="incident_draft", actor=ctx.actor, evidence_verified=True,
        execution_id=args.execution_id, content={**args.model_dump(), "model": ctx.task["model"]},
    )
    return ToolResult(json.dumps({"artifact_id": artifact_id}), {"artifact_id": artifact_id})


class DossierArgs(_Args):
    capability: Literal["deploy", "rollback"]
    candidate_ids: list[int] = Field(default_factory=list, max_length=100)
    concerns: list[str] = Field(default_factory=list, max_length=20)
    draft_reason: str = Field(max_length=500)


def draft_promotion_dossier(ctx: ToolContext, args: DossierArgs) -> ToolResult:
    if args.capability != ctx.data.get("capability"):
        raise ToolDenied("Capability is not the subject of this task")
    eligible = {item["id"]: item for item in ctx.storage.eligible_promotion_ids(args.capability)}
    accepted = [eligible[item] for item in args.candidate_ids if item in eligible]
    rejected = [item for item in args.candidate_ids if item not in eligible]
    artifact_id = ctx.storage.add_agent_artifact(
        task_id=ctx.task["id"], kind="promotion_dossier", actor=ctx.actor, evidence_verified=not rejected,
        capability=args.capability,
        content={
            "candidates": accepted, "rejected_ids": rejected, "concerns": args.concerns,
            "draft_reason": args.draft_reason, "model": ctx.task["model"],
        },
    )
    return ToolResult(
        json.dumps({"artifact_id": artifact_id, "rejected_ids": rejected}), {"artifact_id": artifact_id},
    )


# ---- propose ------------------------------------------------------------------
class RecommendationArgs(_Args):
    commit_sha: str = Field(pattern=SHA)
    action: Literal["deploy", "rollback"] = "deploy"


def create_recommendation(ctx: ToolContext, args: RecommendationArgs) -> ToolResult:
    from gatekeeper.service import run_analysis

    # Объяснение модели — функция diagnose (L2); на L1 рекомендация остаётся детерминированной.
    explain = ctx.explainer is not None and ctx.storage.agent_capability_level("diagnose") >= 2
    result = run_analysis(
        ctx.storage, ctx.github, ctx.settings, ctx.explainer, commit_sha=args.commit_sha, action=args.action,
        explain=explain, actor=ctx.actor, origin="agent", agent_task_id=ctx.task["id"],
    )
    ctx.allowed_job_ids.update(
        item["check_id"] for item in result["snapshot"]["observations"] if item.get("check_id")
    )
    return ToolResult(
        json.dumps({
            "recommendation_id": result["recommendation_id"], "action": result["recommendation"]["action"],
            "duplicate": bool(result.get("duplicate")),
        }),
        result,
    )


def propose_rollback(ctx: ToolContext, args: ExecutionArgs) -> ToolResult:
    execution = ctx.data.get("execution")
    if execution is None or args.execution_id != execution["id"]:
        raise ToolDenied("Execution is not the subject of this task")
    if execution["action"] != "deploy":
        return ToolResult("Rollback is proposed only after a deployment", None)
    # Цель отката вычисляет код, а не модель.
    target = ctx.storage.rollback_target(execution["environment"])
    if target is None:
        return ToolResult("No previous verified state differs from the current sandbox", None)
    result = create_recommendation(ctx, RecommendationArgs(commit_sha=target, action="rollback")).data
    ctx.storage.add_agent_artifact(
        task_id=ctx.task["id"], kind="rollback_proposal", actor=ctx.actor, evidence_verified=True,
        execution_id=execution["id"], recommendation_id=result["recommendation_id"],
        content={"target_sha": target, "recommendation_action": result["recommendation"]["action"]},
    )
    return ToolResult(
        json.dumps({"recommendation_id": result["recommendation_id"], "target_sha": target}), result,
    )


def default_registry() -> Registry:
    return Registry([
        Tool("observe_ci", "observe", 1, "read", ObserveArgs, observe_ci,
             "Read required CI checks for a commit."),
        Tool("fetch_job_logs", "observe", 1, "read", JobLogArgs, fetch_job_logs,
             "Read the tail of a GitHub Actions job log. Only job IDs from this task's snapshot."),
        Tool("read_audit", "observe", 1, "read", ExecutionArgs, read_audit,
             "Read audit events of the execution under review."),
        Tool("find_dispatch_candidate", "observe", 1, "read", ExecutionArgs, find_dispatch_candidate,
             "Find workflow runs that may belong to the execution. Reports only, records nothing."),
        Tool("record_diagnosis", "diagnose", 2, "annotate", DiagnosisArgs, record_diagnosis,
             "Record a diagnosis of failed checks with verbatim quotes from fetched logs."),
        Tool("draft_incident_review", "diagnose", 2, "annotate", IncidentArgs, draft_incident_review,
             "Record a draft incident review for the operator. Audit IDs must come from read_audit."),
        Tool("draft_promotion_dossier", "diagnose", 2, "annotate", DossierArgs, draft_promotion_dossier,
             "Record a draft promotion dossier. The operator still decides."),
        Tool("create_recommendation", "propose", 3, "propose", RecommendationArgs, create_recommendation,
             "Create a deterministic recommendation for a commit. Grants nothing."),
        Tool("propose_rollback", "propose", 3, "propose", ExecutionArgs, propose_rollback,
             "Create a rollback recommendation to the previous verified state computed by code."),
    ])
