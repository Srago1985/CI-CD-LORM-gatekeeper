"""Детерминированная проверка доказательств диагноза (research R7)."""
import re

_SPACES = re.compile(r"\s+")


def normalize(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


def verify_diagnosis(failures: list[dict], logs: dict[int, str]) -> tuple[list[dict], bool]:
    """Удаляет цитаты, которых нет в логе соответствующего job.

    Диагноз считается проверенным, только если у каждого сбоя с категорией,
    отличной от ``unknown``, осталась хотя бы одна подтверждённая цитата и
    ни одна цитата не была удалена.
    """
    verified = bool(failures)
    result = []
    normalized_logs = {job_id: normalize(text) for job_id, text in logs.items()}
    for failure in failures:
        log = normalized_logs.get(failure["job_id"])
        kept, removed = [], []
        for quote in failure.get("quotes", []):
            needle = normalize(quote)
            if log is not None and len(needle) >= 8 and needle in log:
                kept.append(quote)
            else:
                removed.append(quote)
        checked = {**failure, "quotes": kept, "removed_quotes": removed}
        if removed or (failure["category"] != "unknown" and not kept):
            verified = False
            # Непроверенное утверждение не может заявлять высокую или среднюю уверенность.
            if checked.get("confidence") in {"high", "medium"}:
                checked["confidence"] = "low"
                checked["confidence_reason"] = (
                    "Понижено кодом: цитаты не подтверждены логом. " + str(failure.get("confidence_reason", ""))
                )[:500]
        result.append(checked)
    return result, verified
