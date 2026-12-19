# Contract: реестр инструментов агента и протокол модели

## Протокол шага

Запрос к модели: `POST http://127.0.0.1:{GK_LLM_PORT}/api/chat`, `stream: false`,
`options.temperature: 0`, `format`: JSON schema ниже. Сообщения: системное (роль,
список доступных на текущих уровнях инструментов со схемами, запреты), задание задачи,
результаты предыдущих шагов. Недоверенный текст (логи, сообщения коммитов) передаётся
внутри блока `UNTRUSTED_DATA` и никогда не в системном сообщении.

Схема ответа (один из вариантов):

```json
{"type": "tool_call", "tool": "<имя>", "args": { }, "reason": "<≤300 символов>"}
{"type": "final", "summary": "<≤1000 символов>"}
```

Обработка: невалидный JSON / неизвестный инструмент / аргументы не по схеме →
`policy_decision = invalid`, шаг засчитывается; 3 подряд невалидных шага → задача
`abandoned`. Отказ политики → `denied:<reason>`, результат отказа возвращается модели.

## Инструменты

Все аргументы валидируются pydantic (`extra = forbid`). SHA — 40 hex, ID > 0.

### observe_ci (read, observe ≥ L1)
`{"commit_sha": str}` → снимок как в `GitHubObserver.observe` (имена, статусы, run/job ID).

### fetch_job_logs (read, observe ≥ L1)
`{"job_id": int}` → хвост лога (≤ `GK_AGENT_MAX_LOG_BYTES`), сохраняется с хэшем для
проверки цитат. Разрешены только job ID, встречавшиеся в снимках этой задачи.

### read_audit (read, observe ≥ L1)
`{"execution_id": int}` → события журнала этой операции (только операция — предмет задачи).

### find_dispatch_candidate (read, observe ≥ L1)
`{"execution_id": int}` → кандидаты runs `workflow_dispatch` с подходящим run-name;
ничего не записывает.

### record_diagnosis (annotate, diagnose ≥ L2)
```json
{"recommendation_id": int,
 "failures": [{"check": str, "job_id": int,
               "category": "code|test_flaky_suspected|infra|config|unknown",
               "summary": str, "quotes": [str], "suggested_next_step": str}],
 "uncertainty": str}
```
После вызова `evidence.py` удаляет непроверенные цитаты и выставляет `evidence_verified`.
Не меняет рекомендацию.

### draft_incident_review (annotate, diagnose ≥ L2)
`{"execution_id": int, "timeline": [{"audit_id": int, "note": str}], "probable_cause": str,
"open_questions": [str], "suggested_resolution_text": str}` — `audit_id` должны
существовать и относиться к операции, иначе отказ.

### draft_promotion_dossier (annotate, diagnose ≥ L2)
`{"capability": "deploy|rollback", "candidate_ids": [int], "concerns": [str],
"draft_reason": str}` — кандидаты фильтруются детерминированно по правилам повышения
из 001; неподходящие удаляются с пометкой.

### create_recommendation (propose, propose ≥ L3)
`{"commit_sha": str, "action": "deploy|rollback"}` → вызывает тот же код, что
`POST /analyses` (`observe` + `recommend` + `save_analysis`) с `origin = agent`.
Идемпотентно по снимку. Модель не передаёт `action` рекомендации — его вычисляет `recommend()`.

### propose_rollback (propose, propose ≥ L3)
`{"execution_id": int}` → `create_recommendation(action=rollback)` на SHA
непосредственно предыдущего проверенного состояния, вычисленный кодом (не моделью).

## Отсутствующие по построению

`approve`, `reject`, `execute`, `initialize_sandbox`, `resolve_execution`,
`promote_capability`, `pause/resume`, изменение настроек, перезапуск CI, любая запись в
GitHub. Тест проверяет, что реестр при старте содержит только классы
`read|annotate|propose` и уровни ≤ 3.
