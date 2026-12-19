"""Явно opt-in live-проверки изолированного учебного GitHub-репозитория.

Запуск только вручную и только против учебного репозитория без секретов
и production-доступа:

    GK_LIVE_GITHUB_TEST=true  — включает read-only проверки;
    GK_LIVE_GITHUB_DISPATCH=true — дополнительно разрешает реальный
        одноразовый запуск training-deploy.yml (создаёт workflow run).

Требуются переменные GK_REPOSITORY, GK_GITHUB_TOKEN, GK_WORKFLOW_REF,
GK_WORKFLOW_SHA и GK_REQUIRED_CHECKS; значения секретов в коде отсутствуют.
GK_ENVIRONMENT, если задан, обязан быть 'training'.
"""

import json
import os
import time

import pytest

from gatekeeper.github_client import GitHubClient

pytestmark = pytest.mark.skipif(
    os.environ.get("GK_LIVE_GITHUB_TEST", "").lower() != "true",
    reason="live GitHub checks are opt-in: set GK_LIVE_GITHUB_TEST=true",
)

REQUIRED_VARIABLES = ("GK_REPOSITORY", "GK_WORKFLOW_REF", "GK_WORKFLOW_SHA")


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        pytest.skip(f"live GitHub checks require {name}")
    return value


@pytest.fixture(scope="module")
def live() -> dict:
    environment = os.environ.get("GK_ENVIRONMENT", "training")
    if environment != "training":
        pytest.fail("live GitHub checks must only target the training environment")
    # Токен намеренно не входит в этот словарь, чтобы не попадать в repr pytest.
    context = {name: _required(name) for name in REQUIRED_VARIABLES}
    ref = context["GK_WORKFLOW_REF"]
    if not ref.startswith("refs/tags/") or len(ref) <= len("refs/tags/"):
        pytest.fail("GK_WORKFLOW_REF must be a qualified tag ref")
    return context


@pytest.fixture(scope="module")
def client(live: dict):
    github = GitHubClient(
        live["GK_REPOSITORY"], "training", _required("GK_GITHUB_TOKEN"), timeout=30,
    )
    yield github
    github.close()


def test_trusted_release_and_workflow_are_verifiable(live: dict, client: GitHubClient) -> None:
    tag = live["GK_WORKFLOW_REF"].removeprefix("refs/tags/")
    client.verify_immutable_workflow_release(tag, live["GK_WORKFLOW_SHA"])
    client.verify_training_workflow("training-deploy.yml", live["GK_WORKFLOW_SHA"])


def test_ci_result_for_required_sha_is_available(live: dict, client: GitHubClient) -> None:
    raw = os.environ.get("GK_REQUIRED_CHECKS", "")
    if not raw:
        pytest.skip("live CI observation requires GK_REQUIRED_CHECKS")
    required_checks = tuple(json.loads(raw))
    snapshot = client.observe(live["GK_WORKFLOW_SHA"], required_checks)
    assert snapshot.commit_sha == live["GK_WORKFLOW_SHA"]
    assert snapshot.repository == live["GK_REPOSITORY"]
    assert len(snapshot.observations) == len(required_checks)
    for observation in snapshot.observations:
        assert observation.status, "live observation must report an explicit status"


def test_dispatch_returns_run_id_and_verifiable_result(live: dict, client: GitHubClient) -> None:
    if os.environ.get("GK_LIVE_GITHUB_DISPATCH", "").lower() != "true":
        pytest.skip("real dispatch is separately opt-in: set GK_LIVE_GITHUB_DISPATCH=true")
    operation_id = int(time.time())
    commit_sha = live["GK_WORKFLOW_SHA"]
    run_id = client.dispatch("training-deploy.yml", live["GK_WORKFLOW_REF"], commit_sha, operation_id)
    assert type(run_id) is int and run_id > 0

    deadline = time.monotonic() + 300
    run = client.workflow_run(run_id)
    while run["status"] != "completed":
        if time.monotonic() >= deadline:
            pytest.fail(f"workflow run {run_id} did not complete within the live-test deadline")
        time.sleep(10)
        run = client.workflow_run(run_id)

    assert run["id"] == run_id
    assert run["path"] == ".github/workflows/training-deploy.yml"
    assert run["head_sha"] == commit_sha
    assert run["conclusion"] == "success"
    client.verify_workflow_artifact(run_id, operation_id, commit_sha)


def test_agent_reader_reads_recent_commits_and_job_log(live: dict, client: GitHubClient) -> None:
    """T040 (фича 003): read-only методы агента против учебного репозитория.

    Лог берётся у job обязательной проверки на GK_LIVE_LOG_SHA (по умолчанию
    GK_WORKFLOW_SHA). Ничего не записывает в GitHub.
    """
    raw = os.environ.get("GK_REQUIRED_CHECKS", "")
    if not raw:
        pytest.skip("live job log check requires GK_REQUIRED_CHECKS")
    branch = os.environ.get("GK_AGENT_BRANCH", "main")
    commits = client.list_recent_commits(branch, 5)
    assert commits and all(len(sha) == 40 for sha in commits)
    sha = os.environ.get("GK_LIVE_LOG_SHA") or live["GK_WORKFLOW_SHA"]
    snapshot = client.observe(sha, tuple(json.loads(raw)))
    job_ids = [item.check_id for item in snapshot.observations if item.check_id and item.status == "completed"]
    if not job_ids:
        pytest.skip("no completed GitHub Actions job for the chosen SHA")
    log = client.job_logs(job_ids[0], 4096)
    assert log.strip(), "job log must not be empty"
    assert len(log.encode("utf-8")) <= 4096 + 3  # хвост; замена битых байтов может добавить символы
