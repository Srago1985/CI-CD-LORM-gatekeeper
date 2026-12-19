# Implementation Plan: Фоновое ожидание учебного workflow

**Branch**: `004-background-workflow-wait` | **Date**: 2026-12-19 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/004-background-workflow-wait/spec.md`

## Summary

Синхронное ожидание `training-deploy.yml` внутри `POST /executions` заменяется
пошаговым продвижением операции (`advance_workflow`) и фоновым потоком
`WorkflowTracker`. Срок ожидания отсчитывается от dispatch и хранится в SQLite
(по умолчанию 30 минут), отслеживание продолжается после перезапуска, а если сессия
запустившего оператора истекла, операция ждёт подтверждения вместо понижения уровня.

## Technical Context

**Language/Version**: Python 3.11+ (CI — 3.11), TypeScript (React SPA)

**Primary Dependencies**: FastAPI, httpx, sqlite3 (stdlib), React + Vite

**Storage**: SQLite, миграция `ALTER TABLE executions ADD COLUMN` (см. data-model.md)

**Testing**: pytest с имитацией GitHub (`tests/test_end_to_end.py`), подмена времени
через параметр `now`; frontend — `npm run build` и `npm run lint`

**Target Platform**: локальный uvicorn на `127.0.0.1`, Windows и Linux (CI)

**Project Type**: web-service + SPA

**Performance Goals**: опрос GitHub раз в `GK_WORKFLOW_POLL_SECONDS` (5 с) только при
наличии незавершённых операций workflow

**Constraints**: один процесс uvicorn; атомарные переходы состояний; никаких
повторных dispatch

**Scale/Scope**: одна одновременная операция (незавершённая блокирует новые)

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Принцип | Проверка | Итог |
|---|---|---|
| I. Уровни LORM | Фича не меняет уровни и не даёт агенту новых действий; повышение по-прежнему только человеком | ✅ |
| II. Явное одобрение и проверка разрешений | Каждый изменяющий шаг вызывает те же проверки `_check_execution_authorization` с действительной сессией оператора; без сессии — ожидание подтверждения, а не действие; подтверждение повторяет полную проверку; агент отвергается | ✅ |
| III. Доказательства | Состояние `running`/`awaiting_confirmation` и оставшееся время видны в API и интерфейсе; при невозможности проверить условия (срок, сбой) действие не выполняется | ✅ |
| IV. Аудит | Новые события пишутся в той же транзакции, что и переход; подтвердивший оператор фиксируется | ✅ |
| V. Понижение | Неуспех, несоответствие и истечение срока по-прежнему понижают автоматически; выход оператора из системы не является неуспехом и не понижает — это не ослабление, так как действие не выполняется | ✅ |
| Учебная среда | Живые проверки только opt-in, как раньше | ✅ |

Post-design re-check: нарушений нет, Complexity Tracking не требуется.

## Project Structure

### Documentation (this feature)

```text
specs/004-background-workflow-wait/
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/api.md
└── tasks.md
```

### Source Code (repository root)

```text
src/gatekeeper/
├── config.py            # GK_WORKFLOW_TIMEOUT (60–21600, 1800), GK_WORKFLOW_POLL_SECONDS
├── storage.py           # миграция, begin_dispatch с дедлайном и сессией, awaiting/confirm, восстановление
├── execution.py         # advance_workflow (шаг), execute_workflow без ожидания
├── workflow_tracker.py  # новый: WorkflowTracker (поток, tick, recover)
├── github_client.py     # WorkflowMismatch
└── app.py               # lifespan: recover + поток; POST /executions/{id}/confirm

frontend/src/
├── api.ts, types.ts             # confirmExecution, новые поля Execution
└── pages/RecommendationView.tsx # опрос состояния, оставшееся время, кнопка подтверждения

tests/
├── test_workflow_tracker.py     # новый: US1–US4
└── test_end_to_end.py           # поправки под шаговую модель
```

**Structure Decision**: существующая структура «один пакет + SPA»; новый модуль
`workflow_tracker.py` рядом с `execution.py`, по образцу `agent/watcher.py`.
