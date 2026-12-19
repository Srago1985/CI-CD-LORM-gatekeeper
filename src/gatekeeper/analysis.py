import json
import re
from dataclasses import dataclass, replace
from typing import Literal

import httpx

from gatekeeper.github_client import Snapshot


@dataclass(frozen=True)
class Recommendation:
    action: str
    facts: tuple[str, ...]
    uncertainty: str
    expected_result: str
    risks: str
    rollback: str
    alternative: str
    subject_action: Literal["deploy", "rollback"] = "deploy"
    # Качественная уверенность с причиной (без необоснованных чисел — конституция, принцип III).
    confidence: Literal["high", "medium", "low"] = "low"
    confidence_reason: str = ""
    # Рассмотренные альтернативы и причина, по которой они не выбраны.
    alternatives_considered: tuple[dict[str, str], ...] = ()
    mode: str = "deterministic"
    llm_status: str = "not_requested"
    llm_explanation: str | None = None


class LocalModelUnavailable(RuntimeError):
    """The explicitly requested local model is unavailable."""


class LocalExplainer:
    def __init__(
        self, model: str, *, port: int = 11434, timeout: float = 30,
        http: httpx.Client | None = None,
    ):
        if not re.fullmatch(r"[A-Za-z0-9._:/-]+", model) or not 1 <= port <= 65535:
            raise ValueError("Invalid local model name or port")
        self.model = model
        self.port = port
        self._http = http if http is not None else httpx.Client(timeout=timeout, trust_env=False)

    def close(self) -> None:
        self._http.close()

    def explain(self, recommendation: Recommendation) -> str:
        facts = {
            "facts": recommendation.facts,
            "decision": recommendation.action,
            "uncertainty": recommendation.uncertainty,
            "confidence": recommendation.confidence,
        }
        try:
            response = self._http.post(
                f"http://127.0.0.1:{self.port}/api/generate",
                json={
                    "model": self.model,
                    "stream": False,
                    "prompt": (
                        "Explain only the supplied CI facts and uncertainty. "
                        "Do not grant permission or change the decision. "
                        + json.dumps(facts, ensure_ascii=False)
                    ),
                },
                follow_redirects=False,
            )
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LocalModelUnavailable("Local model unavailable") from exc
        if not isinstance(body, dict) or not isinstance(body.get("response"), str):
            raise LocalModelUnavailable("Local model returned an invalid response")
        text = body["response"].strip()
        if not text or len(text) > 10_000:
            raise LocalModelUnavailable("Local model returned an invalid response")
        return text


def explain_locally(recommendation: Recommendation, model: LocalExplainer | None) -> Recommendation:
    if model is None:
        return replace(recommendation, llm_status="not_configured")
    try:
        explanation = model.explain(recommendation)
    except LocalModelUnavailable:
        return replace(recommendation, llm_status="unavailable")
    return replace(
        recommendation, mode="local_llm", llm_status="available", llm_explanation=explanation
    )


def recommend(snapshot: Snapshot, subject_action: Literal["deploy", "rollback"] = "deploy") -> Recommendation:
    if subject_action not in {"deploy", "rollback"}:
        raise ValueError("Invalid recommendation action")
    expected = [
        (item["name"], item["kind"], item["source_id"]) for item in snapshot.required_checks
    ]
    actual = [(item.name, item.kind, item.source_id) for item in snapshot.observations]
    complete = bool(expected) and len(expected) == len(set(expected)) and sorted(expected) == sorted(actual)
    successful = complete and all(
        item.status == "completed" and item.conclusion == "success"
        for item in snapshot.observations
    )
    facts = tuple(
        f"{item.name} ({item.kind}, source {item.source_id}): "
        f"status={item.status}, conclusion={item.conclusion}, "
        f"run={item.run_id}, attempt={item.attempt}, suite={item.suite_id}, check={item.check_id}"
        + (f"; {item.reason}" if item.reason else "")
        for item in snapshot.observations
    )
    if not complete:
        facts += ("Обязательные проверки отсутствуют или неоднозначны.",)
    failed = complete and any(
        item.status == "completed" and item.conclusion not in {"success", None}
        for item in snapshot.observations
    )
    verb = "Деплой" if subject_action == "deploy" else "Откат"
    if successful:
        confidence = "medium"
        confidence_reason = (
            "Все обязательные проверки для этого SHA завершились успешно, но CI не доказывает "
            "корректность развёртывания, а данные могут измениться после проверки."
        )
        alternatives = (
            {"option": "Задержать действие",
             "rejected_because": "Нет наблюдаемых причин: все обязательные проверки успешны."},
            {"option": "Ничего не делать",
             "rejected_because": "Допустимо; рекомендация лишь предлагает действие, решает человек."},
        )
    elif failed:
        confidence = "high"
        confidence_reason = "Обязательная проверка этого SHA завершилась неуспешно: это наблюдаемый факт."
        alternatives = (
            {"option": verb,
             "rejected_because": "Обязательная проверка не прошла; успех не подтверждён."},
            {"option": "Перезапустить CI",
             "rejected_because": "Система не изменяет GitHub; перезапуск — решение человека."},
        )
    else:
        confidence = "low"
        confidence_reason = (
            "Данных недостаточно: проверки отсутствуют, не завершены, неоднозначны или недоступны."
        )
        alternatives = (
            {"option": verb,
             "rejected_because": "Неизвестное состояние CI не считается успехом."},
            {"option": "Дождаться завершения CI и повторить анализ",
             "rejected_because": "Не отвергнуто: это следующий шаг после задержки."},
        )
    return Recommendation(
        action=subject_action if successful else "delay",
        facts=facts,
        uncertainty=(
            "CI не гарантирует корректность развёртывания; данные могут измениться после проверки."
            if successful else
            "Причина проблемы не установлена; отсутствующие или противоречивые данные не считаются успехом."
        ),
        expected_result=(
            ("В учебной среде будет установлен выбранный коммит."
             if subject_action == "deploy" else
             "В учебной среде будет восстановлен выбранный коммит; его пригодность как цели отката нужно проверить.")
            if successful else "Среда останется без изменений до устранения неопределённости."
        ),
        risks="Проверки могут не выявить ошибку; данные CI могут измениться.",
        rollback="Отдельно проанализировать и одобрить возврат к предыдущему коммиту; автоматического отката нет.",
        alternative="Ничего не делать: оставить текущее состояние учебной среды.",
        subject_action=subject_action,
        confidence=confidence,
        confidence_reason=confidence_reason,
        alternatives_considered=alternatives,
    )
