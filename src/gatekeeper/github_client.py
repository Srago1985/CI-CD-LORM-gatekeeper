import base64
import binascii
import hashlib
import io
import json
import re
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

TRAINING_WORKFLOW_SHA256 = "6670f4e2cecd42cd11e69e1a18b24ff54ea48a82af2927ec4ee75f5df32af4f9"


class GitHubUnavailable(RuntimeError):
    """GitHub data is unavailable or cannot be verified."""


class WorkflowMismatch(GitHubUnavailable):
    """A workflow run does not match the approved operation: not a transient failure."""


class DispatchUnknown(RuntimeError):
    """A dispatch may have succeeded despite an unavailable response."""


@dataclass(frozen=True)
class Observation:
    name: str
    kind: str
    source_id: int
    status: str
    conclusion: str | None
    run_id: int | None = None
    attempt: int | None = None
    suite_id: int | None = None
    check_id: int | None = None
    timestamp: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Snapshot:
    repository: str
    commit_sha: str
    environment: str
    required_checks: tuple[dict[str, Any], ...]
    observations: tuple[Observation, ...]
    observed_at: str

    @property
    def fingerprint(self) -> str:
        data = asdict(self)
        del data["observed_at"]
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(encoded.encode()).hexdigest()


class GitHubObserver(Protocol):
    def observe(self, commit_sha: str, required_checks: tuple[dict[str, Any], ...]) -> Snapshot: ...


@runtime_checkable
class GitHubWorkflowObserver(GitHubObserver, Protocol):
    def verify_immutable_workflow_release(self, tag: str, workflow_sha: str) -> None: ...
    def verify_training_workflow(self, workflow: str, workflow_sha: str) -> None: ...
    def dispatch(self, workflow: str, ref: str, commit_sha: str, operation_id: int) -> int: ...
    def workflow_run(self, run_id: int) -> dict: ...
    def verify_workflow_artifact(self, run_id: int, operation_id: int, commit_sha: str) -> None: ...
    # Feature 006: the run pauses at the training environment until the gatekeeper reviews it.
    def pending_deployments(self, run_id: int) -> list[dict]: ...
    def review_pending_deployment(self, run_id: int, environment_id: int, approve: bool, comment: str) -> None: ...
    def workflow_run_approvals(self, run_id: int) -> list[dict]: ...
    def cancel_workflow_run(self, run_id: int) -> None: ...


@runtime_checkable
class GitHubAgentReader(GitHubObserver, Protocol):
    """Read-only GitHub access used by the LLM agent. Nothing here writes to GitHub."""

    def list_recent_commits(self, branch: str, limit: int) -> list[str]: ...
    def job_logs(self, job_id: int, max_bytes: int) -> str: ...
    def list_workflow_runs(self, workflow: str, created_after: str) -> list[dict]: ...


def _trusted_log_location(location: str | None) -> bool:
    if not location:
        return False
    url = urlsplit(location)
    host = (url.hostname or "").lower()
    return (
        url.scheme == "https" and url.username is None and url.password is None
        and url.port in (None, 443)
        and (host.endswith(".blob.core.windows.net") or host.endswith(".actions.githubusercontent.com"))
    )


class GitHubClient:
    def __init__(
        self, repository: str, environment: str, token: str,
        *, timeout: float = 10, http: httpx.Client | None = None,
    ):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Invalid repository")
        self.repository = repository
        self.environment = environment
        self._token = token
        self._http = http if http is not None else httpx.Client(timeout=timeout, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        }

    def verify_immutable_workflow_release(self, tag: str, workflow_sha: str) -> None:
        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", tag)
            or ".." in tag or tag.endswith((".", ".lock"))
            or not re.fullmatch(r"[0-9a-f]{40}", workflow_sha)
        ):
            raise ValueError("Invalid trusted workflow release context")

        def get_object(path: str) -> dict:
            try:
                response = self._http.get(
                    f"https://api.github.com/repos/{self.repository}/{path}",
                    headers=self._headers(), follow_redirects=False,
                )
                response.raise_for_status()
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise GitHubUnavailable("Trusted workflow release data is unavailable") from exc
            if not isinstance(body, dict):
                raise GitHubUnavailable("Trusted workflow release data is invalid")
            return body

        release = get_object(f"releases/tags/{tag}")
        if (
            release.get("tag_name") != tag or release.get("immutable") is not True
            or release.get("draft") is not False
            or not isinstance(release.get("published_at"), str) or not release["published_at"]
        ):
            raise GitHubUnavailable("Workflow release is not a published immutable release")
        ref = get_object(f"git/ref/tags/{tag}")
        target = ref.get("object")
        if ref.get("ref") != f"refs/tags/{tag}" or not isinstance(target, dict):
            raise GitHubUnavailable("Workflow release tag is invalid")
        if target.get("type") == "tag":
            tag_sha = target.get("sha")
            if not isinstance(tag_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", tag_sha):
                raise GitHubUnavailable("Workflow release tag object is invalid")
            tag_object = get_object(f"git/tags/{tag_sha}")
            if tag_object.get("sha") != tag_sha:
                raise GitHubUnavailable("Workflow release tag object is invalid")
            target = tag_object.get("object")
        if not isinstance(target, dict) or target.get("type") != "commit" or target.get("sha") != workflow_sha:
            raise GitHubUnavailable("Workflow release tag does not point to the trusted commit")

    def verify_training_workflow(self, workflow: str, workflow_sha: str) -> None:
        if workflow != "training-deploy.yml" or not re.fullmatch(r"[0-9a-f]{40}", workflow_sha):
            raise ValueError("Invalid trusted workflow context")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/contents/.github/workflows/{workflow}",
                params={"ref": workflow_sha}, headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or body.get("encoding") != "base64" or not isinstance(body.get("content"), str):
                raise GitHubUnavailable("Trusted workflow content is unavailable")
            content = base64.b64decode("".join(body["content"].split()), validate=True)
        except (httpx.HTTPError, ValueError, binascii.Error) as exc:
            raise GitHubUnavailable("Trusted workflow content is unavailable") from exc
        if len(content) > 65536 or hashlib.sha256(content.replace(b"\r\n", b"\n")).hexdigest() != TRAINING_WORKFLOW_SHA256:
            raise GitHubUnavailable("Workflow does not match the trusted training definition")

    def dispatch(self, workflow: str, ref: str, commit_sha: str, operation_id: int) -> int:
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.ya?ml", workflow):
            raise ValueError("Invalid training workflow")
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_./-]*", ref) or ".." in ref or "//" in ref:
            raise ValueError("Invalid training workflow ref")
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha) or type(operation_id) is not int or operation_id <= 0:
            raise ValueError("Invalid operation context")
        try:
            response = self._http.post(
                f"https://api.github.com/repos/{self.repository}/actions/workflows/{workflow}/dispatches",
                headers=self._headers(),
                json={"ref": ref, "inputs": {"commit_sha": commit_sha, "operation_id": str(operation_id)}},
                follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise DispatchUnknown("GitHub dispatch outcome is unknown; do not retry automatically") from exc
        if not isinstance(body, dict) or type(body.get("workflow_run_id")) is not int or body["workflow_run_id"] <= 0:
            raise DispatchUnknown("GitHub dispatch did not return a run ID; do not retry automatically")
        return body["workflow_run_id"]

    def workflow_run(self, run_id: int) -> dict:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("Invalid workflow run ID")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/actions/runs/{run_id}",
                headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubUnavailable("GitHub workflow result is unavailable") from exc
        if (
            not isinstance(body, dict) or type(body.get("id")) is not int or body.get("id") != run_id
            or not isinstance(body.get("status"), str)
        ):
            raise GitHubUnavailable("GitHub workflow run identity is invalid")
        return body

    def _run_list(self, run_id: int, path: str) -> list[dict]:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("Invalid workflow run ID")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/actions/runs/{run_id}/{path}",
                headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubUnavailable("GitHub workflow gate data is unavailable") from exc
        if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
            raise GitHubUnavailable("GitHub returned invalid workflow gate data")
        return body

    def pending_deployments(self, run_id: int) -> list[dict]:
        return self._run_list(run_id, "pending_deployments")

    def workflow_run_approvals(self, run_id: int) -> list[dict]:
        return self._run_list(run_id, "approvals")

    def review_pending_deployment(self, run_id: int, environment_id: int, approve: bool, comment: str) -> None:
        if (
            type(run_id) is not int or run_id <= 0 or type(environment_id) is not int or environment_id <= 0
            or type(approve) is not bool or not 0 < len(comment) <= 200
        ):
            raise ValueError("Invalid deployment review")
        try:
            response = self._http.post(
                f"https://api.github.com/repos/{self.repository}/actions/runs/{run_id}/pending_deployments",
                headers=self._headers(), follow_redirects=False,
                json={"environment_ids": [environment_id], "state": "approved" if approve else "rejected",
                      "comment": comment},
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise GitHubUnavailable("GitHub did not accept the deployment review") from exc

    def cancel_workflow_run(self, run_id: int) -> None:
        if type(run_id) is not int or run_id <= 0:
            raise ValueError("Invalid workflow run ID")
        try:
            response = self._http.post(
                f"https://api.github.com/repos/{self.repository}/actions/runs/{run_id}/cancel",
                headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise GitHubUnavailable("GitHub did not accept the run cancellation") from exc

    def verify_workflow_artifact(self, run_id: int, operation_id: int, commit_sha: str) -> None:
        if (
            type(run_id) is not int or run_id <= 0 or type(operation_id) is not int or operation_id <= 0
            or not re.fullmatch(r"[0-9a-f]{40}", commit_sha)
        ):
            raise ValueError("Invalid workflow artifact context")
        artifacts = self._pages(f"actions/runs/{run_id}/artifacts", "artifacts")
        if len(artifacts) != 1:
            raise GitHubUnavailable("Workflow result artifact is missing or ambiguous")
        artifact = artifacts[0]
        if (
            artifact.get("name") != "gatekeeper-result" or artifact.get("expired") is not False
            or type(artifact.get("size_in_bytes")) is not int
            or not 0 < artifact["size_in_bytes"] <= 1_048_576
        ):
            raise GitHubUnavailable("Workflow result artifact metadata is invalid")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/actions/artifacts/{artifact['id']}/zip",
                headers=self._headers(), follow_redirects=False,
            )
            if response.status_code != 302:
                raise GitHubUnavailable("Workflow artifact download was not redirected")
            location = response.headers.get("location")
            if not location:
                raise GitHubUnavailable("Workflow artifact download location is missing")
            url = urlsplit(location)
            host = (url.hostname or "").lower()
            if (
                url.scheme != "https" or url.username is not None or url.password is not None
                or url.port not in (None, 443)
                or not (host.endswith(".blob.core.windows.net") or host.endswith(".actions.githubusercontent.com"))
            ):
                raise GitHubUnavailable("Workflow artifact download location is not trusted")
            data = bytearray()
            # The signed blob URL must not receive the GitHub token, and the
            # Authorization header must be absent entirely: Azure rejects an
            # empty header value with HTTP 400.
            request = self._http.build_request(
                "GET", location, headers={"Accept-Encoding": "identity"},
            )
            request.headers.pop("Authorization", None)
            download = self._http.send(request, stream=True, follow_redirects=False)
            try:
                download.raise_for_status()
                if download.headers.get("content-encoding", "identity").lower() != "identity":
                    raise GitHubUnavailable("Workflow artifact encoding is invalid")
                for chunk in download.iter_raw():
                    data.extend(chunk)
                    if len(data) > 1_048_576:
                        raise GitHubUnavailable("Workflow result artifact is too large")
            finally:
                download.close()
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                entries = archive.infolist()
                if (
                    len(entries) != 1 or entries[0].filename != "gatekeeper-result.json"
                    or entries[0].is_dir() or entries[0].file_size > 4096
                    or entries[0].flag_bits & 1
                    or entries[0].compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                ):
                    raise GitHubUnavailable("Workflow result artifact contents are invalid")
                result = json.loads(archive.read(entries[0]))
        except (httpx.HTTPError, ValueError, zipfile.BadZipFile, OSError, UnicodeError) as exc:
            raise GitHubUnavailable("Workflow result artifact is unavailable or invalid") from exc
        if result != {"operation_id": str(operation_id), "commit_sha": commit_sha}:
            raise GitHubUnavailable("Workflow result artifact does not match the operation")

    def list_recent_commits(self, branch: str, limit: int) -> list[str]:
        if not re.fullmatch(r"[A-Za-z0-9_.-][A-Za-z0-9_./-]*", branch) or ".." in branch or not 1 <= limit <= 100:
            raise ValueError("Invalid branch or limit")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/commits",
                params={"sha": branch, "per_page": limit}, headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubUnavailable("GitHub commits are unavailable") from exc
        if not isinstance(body, list):
            raise GitHubUnavailable("GitHub returned an invalid commit list")
        shas = [item.get("sha") for item in body if isinstance(item, dict)]
        if len(shas) != len(body) or not all(isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha) for sha in shas):
            raise GitHubUnavailable("GitHub returned an invalid commit list")
        return shas

    def job_logs(self, job_id: int, max_bytes: int) -> str:
        """Return the tail of a GitHub Actions job log (read-only)."""
        if type(job_id) is not int or job_id <= 0 or not 1 <= max_bytes <= 1_048_576:
            raise ValueError("Invalid job log request")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/actions/jobs/{job_id}/logs",
                headers=self._headers(), follow_redirects=False,
            )
            if response.status_code == 200:
                # Некоторые прокси сами следуют редиректу GitHub; ответ всё равно пришёл
                # от api.github.com, поэтому берём его хвост.
                return response.content[-max_bytes:].decode("utf-8", errors="replace")
            if response.status_code != 302 or not _trusted_log_location(response.headers.get("location")):
                raise GitHubUnavailable("Job log location is missing or not trusted")
            # The signed URL must not receive the GitHub token.
            request = self._http.build_request("GET", response.headers["location"])
            request.headers.pop("Authorization", None)
            download = self._http.send(request, stream=True, follow_redirects=False)
            tail = bytearray()
            try:
                download.raise_for_status()
                for chunk in download.iter_bytes():
                    tail.extend(chunk)
                    if len(tail) > max_bytes:
                        del tail[: len(tail) - max_bytes]
            finally:
                download.close()
        except httpx.HTTPError as exc:
            raise GitHubUnavailable("Job log is unavailable") from exc
        return tail.decode("utf-8", errors="replace")

    def list_workflow_runs(self, workflow: str, created_after: str) -> list[dict]:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", workflow) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", created_after
        ):
            raise ValueError("Invalid workflow run query")
        try:
            response = self._http.get(
                f"https://api.github.com/repos/{self.repository}/actions/workflows/{workflow}/runs",
                params={"event": "workflow_dispatch", "created": f">={created_after[:19]}Z", "per_page": 50},
                headers=self._headers(), follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GitHubUnavailable("GitHub workflow runs are unavailable") from exc
        runs = body.get("workflow_runs") if isinstance(body, dict) else None
        if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
            raise GitHubUnavailable("GitHub returned an invalid workflow run list")
        return [
            {key: run.get(key) for key in ("id", "display_title", "head_sha", "status", "conclusion", "created_at", "event")}
            for run in runs
        ]

    def _pages(self, path: str, key: str | None = None, params: dict | None = None) -> list[dict]:
        items: list[dict] = []
        expected_total: int | None = None
        for page in range(1, 101):
            query = {**(params or {}), "per_page": 100, "page": page}
            try:
                response = self._http.get(
                    f"https://api.github.com/repos/{self.repository}/{path}",
                    params=query,
                    headers=self._headers(),
                    follow_redirects=False,
                )
                response.raise_for_status()
                body = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise GitHubUnavailable("GitHub data is unavailable or invalid") from exc
            if key is not None:
                if not isinstance(body, dict) or type(body.get("total_count")) is not int:
                    raise GitHubUnavailable("GitHub returned an incomplete collection")
                total = body["total_count"]
                if expected_total is not None and total != expected_total:
                    raise GitHubUnavailable("GitHub collection changed during pagination")
                expected_total = total
                body = body.get(key)
            if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
                raise GitHubUnavailable("GitHub returned an invalid collection")
            items.extend(body)
            if "next" not in response.links:
                if expected_total is not None and len(items) != expected_total:
                    raise GitHubUnavailable("GitHub returned a partial collection")
                ids = [item.get("id") for item in items]
                if any(type(value) is not int or value <= 0 for value in ids) or len(set(ids)) != len(ids):
                    raise GitHubUnavailable("GitHub returned missing or duplicate identities")
                return items
        raise GitHubUnavailable("GitHub pagination limit exceeded")

    def observe(self, commit_sha: str, required_checks: tuple[dict[str, Any], ...]) -> Snapshot:
        if not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
            raise ValueError("A full lowercase commit SHA is required")
        if not required_checks:
            raise ValueError("At least one required check is required")
        checks = self._pages(f"commits/{commit_sha}/check-runs", "check_runs", {"filter": "all"})
        suites = self._pages(f"commits/{commit_sha}/check-suites", "check_suites")
        statuses = self._pages(f"commits/{commit_sha}/statuses")
        runs = self._pages("actions/runs", "workflow_runs", {"head_sha": commit_sha})
        observations = []
        for required in required_checks:
            if required["kind"] == "check_run":
                observation = self._check_run(required, commit_sha, checks, suites, runs)
            elif required["kind"] == "status":
                observation = self._status(required, statuses, runs)
            else:
                raise ValueError("Invalid required check kind")
            observations.append(observation)
        return Snapshot(
            self.repository, commit_sha, self.environment, tuple(dict(x) for x in required_checks),
            tuple(observations), datetime.now(timezone.utc).isoformat(),
        )

    @staticmethod
    def _unknown(required: dict, reason: str, **identity: Any) -> Observation:
        return Observation(
            required["name"], required["kind"], required["source_id"], "unknown", None,
            reason=reason, **identity,
        )

    def _check_run(
        self, required: dict, sha: str, checks: list[dict], suites: list[dict], runs: list[dict]
    ) -> Observation:
        candidates = [
            item for item in checks
            if item.get("name") == required["name"]
            and item.get("head_sha") == sha
            and isinstance(item.get("app"), dict)
            and item["app"].get("id") == required["source_id"]
            and isinstance(item.get("check_suite"), dict)
        ]
        suite_ids = {item["check_suite"].get("id") for item in candidates}
        matching_runs = [
            run for run in runs if run.get("head_sha") == sha and run.get("check_suite_id") in suite_ids
        ]
        workflow_ids = {run.get("workflow_id") for run in matching_runs}
        if len(workflow_ids) != 1 or None in workflow_ids:
            return self._unknown(required, "Check source or workflow is missing or ambiguous")
        workflow_id = next(iter(workflow_ids))
        workflow_runs = [
            run for run in runs if run.get("head_sha") == sha and run.get("workflow_id") == workflow_id
        ]
        try:
            # Several runs of one workflow can exist for a commit (for example a push
            # run and a pull_request run). The newest one wins; GitHub run ids grow
            # with creation order, so they break ties on equal created_at.
            for run in workflow_runs:
                if type(run["id"]) is not int or run["id"] <= 0:
                    raise ValueError("Invalid workflow identity")
            latest = max(workflow_runs, key=lambda run: (_timestamp(run["created_at"]), run["id"]))
            run_id, attempt, suite_id = latest["id"], latest["run_attempt"], latest["check_suite_id"]
            if any(type(value) is not int or value <= 0 for value in (run_id, attempt, suite_id)):
                raise ValueError("Invalid workflow identity")
        except (KeyError, ValueError, IndexError, TypeError):
            return self._unknown(required, "Workflow identity or ordering is unavailable")
        identity = {"run_id": run_id, "attempt": attempt, "suite_id": suite_id}
        if latest.get("status") != "completed":
            return self._unknown(required, "Latest workflow attempt is not complete", **identity)
        matching_suites = [
            suite for suite in suites if suite.get("id") == suite_id
            and suite.get("head_sha") == sha
            and isinstance(suite.get("app"), dict) and suite["app"].get("id") == required["source_id"]
        ]
        if len(matching_suites) != 1 or matching_suites[0].get("status") != "completed":
            return self._unknown(required, "Latest check suite is missing or incomplete", **identity)
        jobs = self._pages(f"actions/runs/{run_id}/attempts/{attempt}/jobs", "jobs")
        matching_jobs = [job for job in jobs if job.get("name") == required["name"]]
        if len(matching_jobs) != 1:
            return self._unknown(required, "Check job is missing or ambiguous in latest attempt", **identity)
        job = matching_jobs[0]
        if (
            job.get("run_id") != run_id or job.get("head_sha") != sha
            or ("run_attempt" in job and job["run_attempt"] != attempt)
        ):
            return self._unknown(required, "Job does not match the workflow attempt or commit", **identity)
        prefix = f"https://api.github.com/repos/{self.repository}/check-runs/"
        url = job.get("check_run_url")
        if not isinstance(url, str) or not url.startswith(prefix) or not url[len(prefix):].isdigit():
            return self._unknown(required, "Job does not identify a trusted check run", **identity)
        check_id = int(url[len(prefix):])
        selected = [
            check for check in candidates
            if check.get("id") == check_id and check["check_suite"].get("id") == suite_id
        ]
        if len(selected) != 1:
            return self._unknown(required, "Job check run is missing or ambiguous", **identity)
        check = selected[0]
        if job.get("status") != "completed" or check.get("status") != "completed":
            return self._unknown(required, "Job or check run is incomplete", check_id=check_id, **identity)
        if not isinstance(check.get("conclusion"), str) or check["conclusion"] != job.get("conclusion"):
            return self._unknown(required, "Job and check conclusions disagree", check_id=check_id, **identity)
        return Observation(
            required["name"], required["kind"], required["source_id"], "completed",
            check["conclusion"], check_id=check_id, timestamp=check.get("started_at"), **identity,
        )

    def _status(self, required: dict, statuses: list[dict], runs: list[dict]) -> Observation:
        candidates = [
            item for item in statuses if item.get("context") == required["name"]
            and isinstance(item.get("creator"), dict)
            and item["creator"].get("id") == required["source_id"]
        ]
        try:
            candidates.sort(key=lambda item: _timestamp(item["created_at"]))
            if not candidates or (
                len(candidates) > 1
                and _timestamp(candidates[-1]["created_at"]) == _timestamp(candidates[-2]["created_at"])
            ):
                return self._unknown(required, "Status is missing or ordering is ambiguous")
            latest = candidates[-1]
            status_time = _timestamp(latest["created_at"])
            # Only the workflow that publishes this status can supersede it. A status
            # without workflow_id comes from outside GitHub Actions, so runs of other
            # workflows on the commit (or their reruns) say nothing about it.
            workflow_id = required.get("workflow_id")
            if workflow_id is not None:
                source_runs = [run for run in runs if run.get("workflow_id") == workflow_id]
                if not source_runs:
                    return self._unknown(required, "Status workflow has no run for the commit")
                if any(
                    run.get("status") != "completed" or _timestamp(run["run_started_at"]) >= status_time
                    for run in source_runs
                ):
                    return self._unknown(required, "A workflow attempt may supersede the commit status")
            status_id = latest["id"]
            if type(status_id) is not int or status_id <= 0:
                raise ValueError("Invalid status identity")
        except (KeyError, TypeError, ValueError):
            return self._unknown(required, "Status or workflow timing is unavailable")
        state = latest.get("state")
        if state not in {"success", "failure", "error", "pending"}:
            return self._unknown(required, "Status state is invalid")
        return Observation(
            required["name"], required["kind"], required["source_id"],
            "in_progress" if state == "pending" else "completed",
            None if state == "pending" else state,
            check_id=status_id, timestamp=latest["created_at"],
        )


def _timestamp(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Invalid timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)
