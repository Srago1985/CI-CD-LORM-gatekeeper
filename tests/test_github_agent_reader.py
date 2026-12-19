import httpx
import pytest

from gatekeeper.github_client import GitHubAgentReader, GitHubClient, GitHubUnavailable

LOG_URL = "https://results-receiver.actions.githubusercontent.com/logs/77?sig=x"


def client(handler):
    return GitHubClient("example/training", "training", "secret-token",
                        http=httpx.Client(transport=httpx.MockTransport(handler)))


def test_client_satisfies_agent_reader_protocol():
    assert isinstance(client(lambda request: httpx.Response(404)), GitHubAgentReader)


def test_job_logs_follow_trusted_redirect_without_token_and_keep_tail():
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.host == "api.github.com":
            assert request.method == "GET" and request.url.path.endswith("/actions/jobs/77/logs")
            return httpx.Response(302, headers={"location": LOG_URL})
        return httpx.Response(200, content=b"x" * 100 + b"END OF LOG")

    assert client(handler).job_logs(77, 20) == "xxxxxxxxxxEND OF LOG"
    assert "authorization" not in {key.lower() for key in seen[1].headers}


@pytest.mark.parametrize("location", [None, "http://x.blob.core.windows.net/a", "https://evil.example/a"])
def test_job_logs_reject_untrusted_location(location):
    headers = {"location": location} if location else {}
    with pytest.raises(GitHubUnavailable):
        client(lambda request: httpx.Response(302, headers=headers)).job_logs(77, 1000)


def test_recent_commits_and_runs_are_read_only_and_validated():
    methods = []

    def handler(request):
        methods.append(request.method)
        if request.url.path.endswith("/commits"):
            return httpx.Response(200, json=[{"sha": "a" * 40}])
        return httpx.Response(200, json={"workflow_runs": [{"id": 5, "display_title": "t", "secret": "no"}]})

    github = client(handler)
    assert github.list_recent_commits("main", 5) == ["a" * 40]
    assert github.list_workflow_runs("training-deploy.yml", "2026-01-01T00:00:00Z") == [
        {"id": 5, "display_title": "t", "head_sha": None, "status": None, "conclusion": None,
         "created_at": None, "event": None}
    ]
    assert set(methods) == {"GET"}
    with pytest.raises(ValueError):
        github.list_recent_commits("../main", 5)


def test_invalid_commit_list_is_unavailable():
    with pytest.raises(GitHubUnavailable):
        client(lambda request: httpx.Response(200, json=[{"sha": "short"}])).list_recent_commits("main", 5)


def test_job_logs_accept_direct_api_response_and_keep_tail():
    def handler(request):
        assert request.url.host == "api.github.com"
        return httpx.Response(200, content=b"y" * 50 + b"TAIL")

    assert client(handler).job_logs(77, 6) == "yyTAIL"


def test_job_logs_unavailable_on_error_status():
    with pytest.raises(GitHubUnavailable):
        client(lambda request: httpx.Response(410)).job_logs(77, 100)
