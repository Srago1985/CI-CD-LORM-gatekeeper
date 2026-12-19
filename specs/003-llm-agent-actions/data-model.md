# Data Model: LLM-агент

Все таблицы — в той же SQLite; создание через `CREATE TABLE IF NOT EXISTS` и миграцию
колонок в `Storage.initialize` (как сделано для `executions`).

## Изменения существующих сущностей

### recommendations

| Поле | Тип | Правила |
|---|---|---|
| `origin` | TEXT NOT NULL DEFAULT `'operator'` | `operator` \| `agent` |
| `agent_task_id` | INTEGER NULL → `agent_tasks.id` | обязателен, если `origin = agent` |

| `dedupe_key` | TEXT NULL | `<отпечаток снимка>:<действие>` для `origin = agent`, уникальный |

Уникальный частичный индекс по `dedupe_key` — идемпотентность US1 (отпечаток снимка уже
определяет SHA и окружение; каждый анализ сохраняет свой снимок, поэтому индекс по
`snapshot_id` не подходит).

### audit_events

Без изменений схемы. Агент пишет `actor = 'agent:<model>'`,
`action_id = 'agent-task:<id>'`, типы событий: `agent_task_started`,
`agent_tool_call`, `agent_tool_denied`, `agent_step_rejected`, `agent_task_finished`,
`agent_capability_downgraded`, `agent_paused`, `agent_resumed`.

### Guard актора (не таблица)

`Storage.record_decision`, `initialize_sandbox`, `reserve_execution`,
`resolve_execution`, `promote_capability`, `promote_agent_capability` принимают
`actor` и отвергают значения с префиксом `agent:` (`AuthorizationDenied`) до любой
записи. Сессия человека (`session_hash`) по-прежнему обязательна.

## Новые сущности

### agent_tasks

| Поле | Тип | Правила |
|---|---|---|
| `id` | INTEGER PK | |
| `trigger` | TEXT | `ci_completed` \| `execution_terminal` \| `operator_request` \| `agent_followup` |
| `subject_type` | TEXT | `commit` \| `recommendation` \| `execution` \| `capability` |
| `subject_ref` | TEXT | SHA / ID |
| `goal` | TEXT | `analyze` \| `diagnose` \| `incident_review` \| `promotion_dossier` |
| `state` | TEXT | см. переходы |
| `model` | TEXT | имя модели на момент старта |
| `steps_used`, `max_steps` | INTEGER | `max_steps` по умолчанию 8 |
| `started_at`, `finished_at` | TEXT | |
| `failure_reason` | TEXT NULL | ≤ 500 символов |

Уникальность: `(goal, subject_type, subject_ref)` для незавершённых задач.

**Переходы**: `queued → running → (succeeded | failed | abandoned | cancelled)`.
`abandoned` — превышен лимит шагов/времени/ошибок; `cancelled` — останов оператором.
Конечные состояния не меняются.

### agent_tool_calls

| Поле | Тип | Правила |
|---|---|---|
| `id` | INTEGER PK | |
| `task_id` | INTEGER → `agent_tasks.id` | |
| `step` | INTEGER | 1..max_steps |
| `tool` | TEXT | имя из реестра или исходное имя для отклонённых |
| `args_json` | TEXT | после валидации; без секретов |
| `policy_decision` | TEXT | `allowed` \| `denied:<reason>` \| `invalid` |
| `result_summary` | TEXT | ≤ 2000 символов |
| `result_hash` | TEXT NULL | sha256 полного результата (например, лога) |

### agent_artifacts

| Поле | Тип | Правила |
|---|---|---|
| `id` | INTEGER PK | |
| `task_id` | INTEGER → `agent_tasks.id` | |
| `kind` | TEXT | `diagnosis` \| `incident_draft` \| `promotion_dossier` \| `rollback_proposal` |
| `recommendation_id` | INTEGER NULL | для `diagnosis` |
| `execution_id` | INTEGER NULL | для `incident_draft` |
| `capability` | TEXT NULL | для `promotion_dossier` |
| `content_json` | TEXT | структура по kind (см. contracts/agent-tools.md) |
| `evidence_verified` | INTEGER 0/1 | для `diagnosis`; иначе 1 если ссылки на ID проверены |
| `human_feedback` | TEXT NULL | `confirmed` \| `wrong` |
| `feedback_by`, `feedback_at` | TEXT NULL | только человек |

Артефакт неизменяем, кроме полей отзыва.

### agent_capabilities

| Поле | Тип | Правила |
|---|---|---|
| `name` | TEXT PK | `observe` \| `diagnose` \| `propose` |
| `current_level` | INTEGER | 0..3 (CHECK ≤ 3) |
| `registered_level` | INTEGER | 1, 2, 3 соответственно |
| `consecutive_evidence_failures` | INTEGER | сбрасывается при успешной проверке |
| `model` | TEXT | смена модели → сброс к `registered_level`, счётчик 0 |
| `version` | INTEGER | инкремент при любом изменении |
| `downgraded_at` | TEXT NULL | |

### agent_control (одна строка)

| Поле | Тип | Правила |
|---|---|---|
| `id` | INTEGER PK CHECK (id = 1) | |
| `paused` | INTEGER 0/1 | меняет только человек через API |
| `changed_by`, `changed_at` | TEXT | |

## Инструмент → минимальный уровень возможности

| Инструмент | Возможность | Нужен уровень | Класс |
|---|---|---|---|
| `observe_ci` | observe | L1 | read |
| `read_audit` | observe | L1 | read |
| `fetch_job_logs` | observe | L1 | read |
| `find_dispatch_candidate` | observe | L1 | read |
| `record_diagnosis` | diagnose | L2 | annotate |
| `draft_incident_review` | diagnose | L2 | annotate |
| `draft_promotion_dossier` | diagnose | L2 | annotate |
| `create_recommendation` | propose | L3 | propose |
| `propose_rollback` | propose | L3 | propose |

Политика отказывает, если `current_level` возможности ниже требуемого.
