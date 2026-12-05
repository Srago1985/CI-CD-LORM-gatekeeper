import ipaddress
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from gatekeeper.auth import SESSION_SECONDS, current_operator, login, require_csrf, token_hash
from gatekeeper.analysis import LocalExplainer, explain_locally, recommend
from gatekeeper.authorization import AuthorizationDenied
from gatekeeper.config import Settings
from gatekeeper.execution import execute_local, execute_workflow
from gatekeeper.github_client import (
    GitHubClient, GitHubObserver, GitHubUnavailable, GitHubWorkflowObserver, Observation, Snapshot,
)
from gatekeeper.storage import DecisionConflict, Storage


class LoginRequest(BaseModel):
    name: str
    password: str


class AnalysisRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    environment: str
    action: Literal["deploy", "rollback"] = "deploy"
    explanation_mode: Literal["deterministic", "local_llm"] = "deterministic"


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    action: Literal["deploy", "rollback"]
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$", min_length=40, max_length=40)
    environment: str
    snapshot_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)
    acknowledged: Literal[True]


class ExecutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: int = Field(gt=0)
    mode: Literal["local", "github_workflow"] = "local"
    workflow_ref_risk_acknowledged: Literal[True] | None = None


class BaselineRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recommendation_id: int = Field(gt=0)
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$", min_length=40, max_length=40)
    environment: str
    snapshot_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)
    acknowledged: Literal[True]


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)
    acknowledged: Literal[True]


class PromotionConfirmations(BaseModel):
    model_config = ConfigDict(extra="forbid")

    diagnoses: Literal[True]
    risks: Literal[True]
    approval: Literal[True]
    bounds: Literal[True]
    rollback: Literal[True]


class PromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewed_ids: list[int] = Field(min_length=1)
    reason: str = Field(min_length=1, max_length=500)
    confirmations: PromotionConfirmations


def create_app(settings: Settings | None = None, *, github: GitHubObserver | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings if settings is not None else Settings.from_env()
        app.state.storage = Storage(app.state.settings.database)
        app.state.storage.initialize(app.state.settings)
        owned_github = None
        if github is None:
            owned_github = GitHubClient(
                app.state.settings.repository, app.state.settings.environment,
                app.state.settings.github_token, timeout=app.state.settings.github_timeout,
            )
        app.state.github = github if github is not None else owned_github
        owned_llm = (
            LocalExplainer(
                app.state.settings.llm_model, port=app.state.settings.llm_port,
                timeout=app.state.settings.llm_timeout,
            )
            if app.state.settings.llm_model else None
        )
        app.state.llm = owned_llm
        try:
            yield
        finally:
            if owned_github is not None:
                owned_github.close()
            if owned_llm is not None:
                owned_llm.close()

    app = FastAPI(title="Training Release Gatekeeper", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])

    static_path = Path(__file__).parent / "static"
    if not (static_path / "index.html").is_file() or not (static_path / "assets").is_dir():
        raise RuntimeError(
            "Built frontend is missing: run 'npm ci && npm run build' in the frontend directory"
        )
    app.mount(
        "/assets",
        StaticFiles(directory=static_path / "assets"),
        name="static-assets",
    )

    @app.middleware("http")
    async def local_requests_only(request: Request, call_next):
        try:
            is_local = request.client is not None and ipaddress.ip_address(request.client.host).is_loopback
        except ValueError:
            is_local = False
        if not is_local:
            return JSONResponse(status_code=403, content={"detail": "Loopback access only"})
        origin = request.headers.get("origin")
        if origin:
            parsed = urlsplit(origin)
            if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
                return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected"})
        return await call_next(request)

    @app.exception_handler(sqlite3.Error)
    async def storage_error(request: Request, exc: sqlite3.Error):
        return JSONResponse(status_code=503, content={"detail": "Storage or audit unavailable"})

    @app.get("/")
    def home():
        return FileResponse(static_path / "index.html")

    @app.get("/ui-context")
    def ui_context(request: Request):
        # Та же информация, что была на публичной главной странице шаблонов.
        app_settings = request.app.state.settings
        return {
            "repository": app_settings.repository,
            "environment": app_settings.environment,
            "workflow_dispatch_enabled": app_settings.workflow_dispatch_enabled,
        }

    @app.post("/session")
    def create_session(credentials: LoginRequest, request: Request, response: Response):
        result = login(request.app.state.storage, credentials.name, credentials.password)
        if result is None:
            raise HTTPException(status_code=401, detail="Invalid credentials or inactive operator")
        session, csrf = result
        response.set_cookie(
            "gatekeeper_session", session, httponly=True, samesite="strict",
            secure=request.url.scheme == "https", max_age=SESSION_SECONDS,
        )
        return {"name": credentials.name, "csrf_token": csrf}

    @app.get("/session")
    def session_info(request: Request):
        return {"name": current_operator(request)["name"]}

    @app.post("/session/logout")
    def logout(request: Request, response: Response):
        operator = current_operator(request)
        require_csrf(request, operator)
        request.app.state.storage.delete_session(
            token_hash(request.cookies["gatekeeper_session"]), operator["name"]
        )
        response.delete_cookie("gatekeeper_session")
        return {"status": "logged_out"}

    @app.post("/analyses")
    def create_analysis(payload: AnalysisRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        settings = request.app.state.settings
        if payload.environment != settings.environment:
            raise HTTPException(status_code=400, detail="Environment is not configured")
        try:
            snapshot = request.app.state.github.observe(payload.commit_sha, settings.required_checks)
        except GitHubUnavailable:
            snapshot = Snapshot(
                settings.repository, payload.commit_sha, settings.environment, settings.required_checks,
                tuple(
                    Observation(
                        check["name"], check["kind"], check["source_id"], "unknown", None,
                        reason="GitHub data is unavailable or invalid",
                    )
                    for check in settings.required_checks
                ),
                datetime.now(timezone.utc).isoformat(),
            )
        recommendation = recommend(snapshot, payload.action)
        if payload.explanation_mode == "local_llm":
            recommendation = explain_locally(recommendation, request.app.state.llm)
        try:
            return request.app.state.storage.save_analysis(snapshot, recommendation, operator["name"])
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/recommendations/{recommendation_id}")
    def get_recommendation(recommendation_id: int, request: Request):
        current_operator(request)
        result = request.app.state.storage.get_analysis(recommendation_id)
        if result is None:
            raise HTTPException(status_code=404, detail="Recommendation not found")
        return result

    @app.get("/recommendations/{recommendation_id}/view")
    def view_recommendation(recommendation_id: int):
        # SPA-оболочка доступна без сессии; данные защищены на JSON-маршрутах.
        return FileResponse(static_path / "index.html")

    @app.post("/recommendations/{recommendation_id}/decision")
    def decide(recommendation_id: int, payload: DecisionRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        try:
            return request.app.state.storage.record_decision(
                recommendation_id, operator["name"], token_hash(request.cookies["gatekeeper_session"]),
                decision=payload.decision, action=payload.action, commit_sha=payload.commit_sha,
                environment=payload.environment, fingerprint=payload.snapshot_fingerprint,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/recommendations/{recommendation_id}/decision")
    def get_decision(recommendation_id: int, request: Request):
        current_operator(request)
        if request.app.state.storage.get_analysis(recommendation_id) is None:
            raise HTTPException(status_code=404, detail="Recommendation not found")
        return request.app.state.storage.get_decision(recommendation_id)

    @app.post("/executions")
    def execute(payload: ExecutionRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        try:
            if payload.mode == "github_workflow":
                if payload.workflow_ref_risk_acknowledged is not True:
                    raise HTTPException(status_code=400, detail="Workflow ref risk must be acknowledged")
                if not request.app.state.settings.workflow_dispatch_enabled:
                    raise HTTPException(status_code=409, detail="GitHub workflow dispatch is not enabled")
                if not isinstance(request.app.state.github, GitHubWorkflowObserver):
                    raise HTTPException(status_code=503, detail="GitHub workflow client is unavailable")
                return execute_workflow(
                    request.app.state.storage, request.app.state.github, request.app.state.settings,
                    payload.approval_id, operator["name"], token_hash(request.cookies["gatekeeper_session"]),
                )
            return execute_local(
                request.app.state.storage, request.app.state.github, request.app.state.settings,
                payload.approval_id, operator["name"], token_hash(request.cookies["gatekeeper_session"]),
            )
        except GitHubUnavailable as exc:
            raise HTTPException(status_code=503, detail="GitHub CI unavailable") from exc
        except AuthorizationDenied as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/sandbox/initialize")
    def initialize_sandbox(payload: BaselineRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        try:
            snapshot = request.app.state.github.observe(payload.commit_sha, request.app.state.settings.required_checks)
            return request.app.state.storage.initialize_sandbox(
                payload.recommendation_id, operator["name"], token_hash(request.cookies["gatekeeper_session"]),
                snapshot, commit_sha=payload.commit_sha, environment=payload.environment,
                fingerprint=payload.snapshot_fingerprint,
            )
        except GitHubUnavailable as exc:
            raise HTTPException(status_code=503, detail="GitHub CI unavailable") from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/executions/{execution_id}")
    def get_execution(execution_id: int, request: Request):
        current_operator(request)
        execution = request.app.state.storage.get_execution(execution_id)
        if execution is None:
            raise HTTPException(status_code=404, detail="Execution not found")
        return execution

    @app.post("/executions/{execution_id}/resolve")
    def resolve_execution(execution_id: int, payload: ResolveRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        try:
            return request.app.state.storage.resolve_execution(
                execution_id, operator["name"], token_hash(request.cookies["gatekeeper_session"]), payload.reason
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/capabilities")
    def capabilities(request: Request):
        current_operator(request)
        settings = request.app.state.settings
        return {
            "capabilities": request.app.state.storage.list_capabilities(),
            "promotion_min_count": settings.promotion_min_count,
            "promotion_min_period_seconds": settings.promotion_min_period_seconds,
        }

    @app.get("/capabilities/view")
    def capabilities_view():
        return FileResponse(static_path / "index.html")

    @app.post("/capabilities/{action}/promotion")
    def promote(action: Literal["deploy", "rollback"], payload: PromotionRequest, request: Request):
        operator = current_operator(request)
        require_csrf(request, operator)
        settings = request.app.state.settings
        if settings.promotion_min_count is None or settings.promotion_min_period_seconds is None:
            raise HTTPException(status_code=503, detail="Promotion thresholds are not configured")
        try:
            return request.app.state.storage.promote_capability(
                action=action, actor=operator["name"], session_hash=token_hash(request.cookies["gatekeeper_session"]),
                reviewed_ids=payload.reviewed_ids, min_count=settings.promotion_min_count,
                min_period_seconds=settings.promotion_min_period_seconds, reason=payload.reason,
                confirmations=payload.confirmations.model_dump(),
            )
        except DecisionConflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.get("/audit")
    def audit(request: Request, after_id: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=200)):
        current_operator(request)
        return request.app.state.storage.list_audit(after_id, limit)

    @app.get("/audit/view")
    def audit_view():
        return FileResponse(static_path / "index.html")

    @app.get("/{path:path}")
    async def spa_fallback(path: str):
        # Файлы из корня собранного фронтенда (favicon и т.п.) без обхода путей.
        candidate = (static_path / path).resolve()
        if candidate.parent == static_path.resolve() and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(static_path / "index.html")

    return app


app = create_app()
