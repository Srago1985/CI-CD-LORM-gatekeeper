"""Клиент локальной модели для агента: Ollama /api/chat со структурированным выводом.

Модель вызывается только на 127.0.0.1 и отвечает одним JSON-шагом по схеме.
Невалидный ответ — значение ``InvalidStep``, а не исключение: цикл агента
записывает его как отклонённый шаг.
"""
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class AgentStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["tool_call", "final"]
    tool: str | None = Field(default=None, max_length=100)
    args: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(default="", max_length=300)
    summary: str = Field(default="", max_length=1000)


STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "type": {"type": "string", "enum": ["tool_call", "final"]},
        "tool": {"type": "string"},
        "args": {"type": "object"},
        "reason": {"type": "string"},
        "summary": {"type": "string"},
    },
    "required": ["type"],
}


@dataclass(frozen=True)
class InvalidStep:
    reason: str
    raw: str = ""


class AgentModel(Protocol):
    name: str

    def step(self, messages: list[dict[str, str]]) -> AgentStep | InvalidStep: ...


def parse_step(text: str) -> AgentStep | InvalidStep:
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return InvalidStep("Model response is not valid JSON", str(text)[:500])
    try:
        step = AgentStep.model_validate(data)
    except ValidationError as exc:
        return InvalidStep(f"Model response does not match the step schema: {exc.errors()[0]['msg']}", text[:500])
    if step.type == "tool_call" and not step.tool:
        return InvalidStep("Tool call without a tool name", text[:500])
    return step


class OllamaAgentModel:
    def __init__(
        self, model: str, *, port: int = 11434, timeout: float = 120, http: httpx.Client | None = None,
    ):
        if not re.fullmatch(r"[A-Za-z0-9._:/-]+", model) or not 1 <= port <= 65535:
            raise ValueError("Invalid local model name or port")
        self.name = model
        self.port = port
        self._http = http if http is not None else httpx.Client(timeout=timeout, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def step(self, messages: list[dict[str, str]]) -> AgentStep | InvalidStep:
        try:
            response = self._http.post(
                f"http://127.0.0.1:{self.port}/api/chat",
                json={
                    "model": self.name, "messages": messages, "stream": False,
                    "format": STEP_SCHEMA, "options": {"temperature": 0},
                },
                follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            return InvalidStep(f"Local model unavailable: {type(exc).__name__}")
        message = body.get("message") if isinstance(body, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or len(content) > 20_000:
            return InvalidStep("Local model returned an invalid response")
        return parse_step(content)
