# Data Model: Фоновое ожидание учебного workflow

## Таблица `executions` — новые столбцы

Добавляются миграцией `ALTER TABLE ... ADD COLUMN` в `Storage.initialize` (как ранее
`execution_mode`). Для локального режима остаются `NULL`.

| Столбец | Тип | Назначение |
|---|---|---|
| `dispatched_at` | INTEGER | Время перехода в `dispatching`, секунды эпохи |
| `deadline_at` | INTEGER | `dispatched_at + GK_WORKFLOW_TIMEOUT` |
| `launched_by` | TEXT | Оператор, запустивший операцию |
| `launch_session_hash` | TEXT | SHA-256 токена сессии запуска (как `sessions.token_hash`) |
| `resume_state` | TEXT | Для `awaiting_confirmation`: состояние, из которого продолжить |

`launch_session_hash` не раскрывается через API и аудит.

## Состояния операции режима workflow

```text
reserved ──begin_dispatch──▶ dispatching ──record_dispatch_run──▶ running
running ──run+артефакт+CI подтверждены──▶ verifying ──apply──▶ sandbox_applied ──verify──▶ verified_success

running | verifying | sandbox_applied ──сессия запуска недействительна──▶ awaiting_confirmation
awaiting_confirmation ──confirm (активный оператор)──▶ resume_state ──▶ …

running | verifying | sandbox_applied ──срок истёк──▶ unverifiable (+ понижение)
running ──run неуспешен──▶ failed (+ понижение)
running ──несоответствие run──▶ unverifiable/incident (+ понижение, как сейчас)
dispatching (без run ID) ──перезапуск──▶ dispatch_unknown (+ понижение)
```

`awaiting_confirmation` входит во множество незавершённых состояний: блокирует новые
операции и доступно для `resolve`.

## Новые события аудита

| `type` | `action_id` | `result` | Когда |
|---|---|---|---|
| `workflow_tracking_resumed` | `execution:N` | состояние | При запуске для незавершённой операции |
| `workflow_timed_out` | id рекомендации | `unverifiable` | Истёк срок (вместе с `execution_incident`, `capability_demoted`) |
| `execution_awaiting_confirmation` | id рекомендации | `awaiting_confirmation` | Сессия запуска недействительна |
| `execution_confirmed` | id рекомендации | `resume_state` | Оператор подтвердил продолжение |

## Настройки

| Переменная | По умолчанию | Диапазон |
|---|---|---|
| `GK_WORKFLOW_TIMEOUT` | 1800 | 60–21600 (было 1–600, по умолчанию 120) |
| `GK_WORKFLOW_POLL_SECONDS` | 5 | 2–60 |
