# Contract: HTTP API агента

Все маршруты — loopback, сессия оператора; изменяющие — с `X-CSRF-Token`.
Существующие маршруты 001 не меняются, кроме полей ответа ниже.

## Изменения ответов

- `GET /recommendations/{id}`: + `origin` (`operator|agent`), + `agent_task_id`,
  + `agent_artifacts: [...]` (диагнозы с `evidence_verified`, `human_feedback`).
- `GET /executions/{id}`: + `agent_artifacts` (черновики разбора).
- `GET /capabilities`: + `agent_capabilities: [{name, current_level, registered_level, model, downgraded_at}]`.

## Новые маршруты

| Метод и путь | Назначение | Ответы |
|---|---|---|
| `GET /agent` | состояние: `enabled` (env), `paused`, модель, уровни, текущая задача | 200 |
| `POST /agent/pause` `{acknowledged: true}` | останов; текущая задача → `cancelled` на ближайшем шаге | 200, 409 если выключен env |
| `POST /agent/resume` `{acknowledged: true}` | возобновление | 200, 409 |
| `GET /agent/tasks?after_id&limit≤100` | список задач | 200 |
| `GET /agent/tasks/{id}` | задача с шагами (`agent_tool_calls`) | 200, 404 |
| `POST /agent/tasks` `{goal: "promotion_dossier", capability: "deploy|rollback"}` или `{goal: "diagnose", recommendation_id}` | запуск задачи оператором | 202, 409 (на паузе/дубликат) |
| `POST /agent/artifacts/{id}/feedback` `{feedback: "confirmed|wrong", acknowledged: true}` | отзыв человека; `wrong` → понижение возможности по R9 | 200, 404, 409 |
| `POST /agent/capabilities/{name}/promotion` `{reason, acknowledged: true}` | повышение возможности агента на один уровень, не выше `registered_level` | 200, 409 |
| `GET /agent/view` | SPA-оболочка | 200 |

## Конфигурация (переменные окружения)

| Переменная | По умолчанию | Описание |
|---|---|---|
| `GK_AGENT_ENABLED` | `false` | включить воркер агента (требует `GK_LLM_MODEL`) |
| `GK_AGENT_POLL_SECONDS` | `30` | период поллинга GitHub, 10..3600 |
| `GK_AGENT_MAX_STEPS` | `8` | шагов на задачу, 1..20 |
| `GK_AGENT_TASK_TIMEOUT` | `300` | секунд на задачу, 1..1800 |
| `GK_AGENT_MAX_LOG_BYTES` | `65536` | хвост лога на job |
| `GK_AGENT_EVIDENCE_FAILURE_LIMIT` | `3` | подряд провалов цитат до понижения `diagnose` |

Права токена GitHub не расширяются: логи jobs читаются с Actions: read.
