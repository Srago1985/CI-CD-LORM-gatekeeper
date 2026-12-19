"""Фальшивые GitHub и модель для тестов агента (Ollama не нужен)."""
import json

from gatekeeper.agent.llm import AgentStep, InvalidStep, parse_step
from gatekeeper.github_client import GitHubUnavailable, Observation, Snapshot

GREEN = "a" * 40
RED = "b" * 40
JOB = 77


class FakeAgentGitHub:
    def __init__(self):
        self.commits = [GREEN]
        self.results = {GREEN: ("completed", "success"), RED: ("completed", "failure")}
        self.logs = {JOB: "##[group]Run pytest\nE   AssertionError: expected 2 but got 3\nFAILED tests/test_math.py::test_add\n"}
        self.runs = []
        self.fail = False
        self.log_requests = []

    def observe(self, sha, required):
        if self.fail:
            raise GitHubUnavailable("down")
        status, conclusion = self.results.get(sha, ("completed", "success"))
        return Snapshot(
            "example/training", sha, "training", required,
            (Observation("tests", "check_run", 1, status, conclusion,
                         run_id=4, attempt=1, suite_id=2, check_id=JOB),),
            "2026-01-01T10:00:00Z",
        )

    def list_recent_commits(self, branch, limit):
        if self.fail:
            raise GitHubUnavailable("down")
        return self.commits[:limit]

    def job_logs(self, job_id, max_bytes):
        self.log_requests.append(job_id)
        return self.logs[job_id][-max_bytes:]

    def list_workflow_runs(self, workflow, created_after):
        return list(self.runs)


def call(tool, **args):
    return AgentStep(type="tool_call", tool=tool, args=args, reason="test")


def final(summary="done"):
    return AgentStep(type="final", summary=summary)


class FakeModel:
    name = "fake-model"

    def __init__(self, replies=()):
        self.replies = list(replies)
        self.messages = []

    def step(self, messages):
        self.messages.append(json.loads(json.dumps(messages)))
        if not self.replies:
            return final("no more replies")
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(messages)
        if isinstance(reply, str):
            return parse_step(reply)
        return reply


__all__ = ["FakeAgentGitHub", "FakeModel", "call", "final", "InvalidStep", "GREEN", "RED", "JOB"]
