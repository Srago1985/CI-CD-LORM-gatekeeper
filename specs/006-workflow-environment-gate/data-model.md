# Data Model: фича 006

## executions

| Колонка | Тип | Смысл |
|---|---|---|
| `gate_approved_at` | INTEGER NULL | Время (unix) записи одобрения gate. NULL — gatekeeper не одобрял run. |

Миграция: `ALTER TABLE executions ADD COLUMN gate_approved_at INTEGER`.

## Переходы

- `running` (gate не одобрен) → `running` (gate одобрен): `approve_workflow_gate`. Повторный вызов,
  пока развёртывание ещё ждёт в GitHub, только перепроверяет разрешение.
- `running` (gate не одобрен) → `blocked`: `reject_workflow_gate`, без понижения.
- `running` без gate, run выполняется → `incident` с понижением (`record_incident`).

## Аудит

| Тип | Актор | Результат | evidence |
|---|---|---|---|
| `workflow_gate_approved` | оператор сессии | `approved` | `execution_id`, `github_run_id`, `environment_id` |
| `workflow_gate_denied` | оператор сессии | причина | — (отказ проверки, перед отклонением) |
| `workflow_gate_rejected` | `system` | `blocked` | `execution_id`, `github_run_id`, `reason` |
