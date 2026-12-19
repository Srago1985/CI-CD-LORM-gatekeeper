# Tasks: Фоновое ожидание учебного workflow

**Input**: [spec.md](./spec.md), [plan.md](./plan.md), [research.md](./research.md),
[data-model.md](./data-model.md), [contracts/api.md](./contracts/api.md),
[quickstart.md](./quickstart.md) и конституция проекта.

**Тестирование**: обязательно по конституции (Development Workflow). Тесты каждого этапа
пишутся до реализации и должны сначала падать. Время в тестах подменяется параметром
`now`; фоновый поток в тестах не запускается (`start_background_threads=False`),
`tick()` вызывается вручную.

**Статус реализации**: T001–T025 выполнены 2026-12-19. T025 проверен вживую на
`Srago1985/CI-CD-LORM-gatekeeper`: приложение запущено через uvicorn на временной БД и
пройдено по HTTP. Три запуска `training-deploy.yml` (runs 50482536322, 50482588998,
50482638176, все `success`): (1) ответ запуска через ~5,5 с с `running`, трекер довёл
до `verified_success`; (2) выход оператора во время run → `awaiting_confirmation` с
`resume_state = running`, уровень L4 сохранён, подтверждение другой сессией →
`verified_success`; (3) остановка uvicorn во время run и новый запуск →
`workflow_tracking_resumed`, затем `verified_success`. Инцидентов и понижений нет.
Вместо `tests/test_github_live.py` использован отдельный сценарий: тот тест вызывает
клиент GitHub напрямую и фоновое ожидание не проверяет. Сценарий перенесён в opt-in
`tests/test_workflow_live.py` и повторно пройден вживую (3 passed). Отличия от плана: вместо параметра `now`
шаги принимают функцию-часы `clock` (так тест может перевести время во время проверки
артефакта); `GET /recommendations/{id}/decision` дополнительно отдаёт `execution_id`,
чтобы страница находила операцию после перезагрузки или нового входа; подтверждение,
закончившееся инцидентом, отвечает 200 с состоянием `incident` (contracts/api.md).

**Формат**: `- [X] T001 [P?] [USn?] Описание с путём`; `[P]` — задача не конфликтует по
файлам и не зависит от незавершённых задач того же этапа.

## Phase 1: Подготовка

- [X] T001 [P] В `src/gatekeeper/config.py`: `GK_WORKFLOW_TIMEOUT` по умолчанию 1800, диапазон 60–21600; новый `GK_WORKFLOW_POLL_SECONDS` (по умолчанию 5, 2–60) — data-model.md «Настройки»; тесты диапазонов в `tests/test_auth_storage.py`.
- [X] T002 [P] В `src/gatekeeper/github_client.py` ввести `WorkflowMismatch(GitHubUnavailable)`; в `src/gatekeeper/execution.py` `_validate_workflow_run` бросает его (research R5).

## Phase 2: Фундамент (блокирует все истории)

### Тесты

- [X] T003 Тесты миграции в `tests/test_workflow_tracker.py`: столбцы `executions.dispatched_at`, `executions.deadline_at`, `executions.launched_by`, `executions.launch_session_hash`, `executions.resume_state` (data-model.md «Таблица executions») добавляются к существующей БД без потери данных; `begin_dispatch` заполняет первые четыре.

### Реализация

- [X] T004 В `src/gatekeeper/storage.py`: миграция столбцов `executions.*` из data-model.md; `begin_dispatch(..., now, timeout)` пишет `dispatched_at`, `deadline_at`, `launched_by`, `launch_session_hash`; `get_execution` возвращает новые поля, кроме `launch_session_hash` (contracts/api.md).
- [X] T005 В `src/gatekeeper/storage.py`: `awaiting_confirmation` добавить во все списки незавершённых состояний (блокировка новых операций, `resolve`, `_record_incident`), `workflow_executions_to_track()` для `running`/`verifying`/`sandbox_applied` режима workflow, `session_active(name, session_hash, now)`.
- [X] T006 В `src/gatekeeper/execution.py`: `advance_workflow(storage, github, settings, execution_id, actor, session_hash, now)` — один шаг по состоянию (research R2), без `sleep`; проверка срока в начале шага и после проверки артефакта (R4); сбой чтения в `running` не завершает операцию (R5); удалить `_wait_for_workflow`.

**Checkpoint**: шаг продвижения работает и покрыт тестами Phase 3.

## Phase 3: US1 — Запуск без удержания запроса (P1)

### Тесты

- [X] T007 [US1] В `tests/test_workflow_tracker.py`: run остаётся `queued` → `POST /executions` возвращает `running` с `github_run_id` и `deadline_at` после одного запроса run; после `tick()` с завершённым run — `verified_success` и прежние события аудита; неуспешный run после `tick()` → `failed` с понижением.

### Реализация

- [X] T008 [US1] `src/gatekeeper/execution.py`: `execute_workflow` после `record_dispatch_run` выполняет один `advance_workflow` и возвращает операцию (research R3).
- [X] T009 [US1] Новый `src/gatekeeper/workflow_tracker.py`: `WorkflowTracker` с `tick(now=None)`, циклом `GK_WORKFLOW_POLL_SECONDS`, `start()`/`stop()` по образцу `agent/watcher.py`; шаг для каждой операции из `workflow_executions_to_track()` с `launched_by`/`launch_session_hash`.
- [X] T010 [US1] `src/gatekeeper/app.py`: `create_app(..., start_background_threads=True)` (заменяет `start_agent_thread`, старое имя оставить совместимым), создание трекера в `lifespan` при `GK_WORKFLOW_DISPATCH_ENABLED`, остановка при завершении.
- [X] T011 [US1] Поправить `tests/test_end_to_end.py` под шаговую модель там, где ожидалось синхронное завершение медленного run.

## Phase 4: US2 — Долгая очередь без понижения (P1)

### Тесты

- [X] T012 [US2] В `tests/test_workflow_tracker.py`: run в `queued` при `now = dispatched_at + 1200` (срок 1800) — операция остаётся `running`; затем завершается `verified_success`, deploy остаётся L4. При `now > deadline_at` — `unverifiable`, понижение, событие `workflow_timed_out`. Истечение срока после проверки артефакта — тоже `unverifiable`. Временный `GitHubUnavailable` до срока не завершает операцию; `WorkflowMismatch` — инцидент.

### Реализация

- [X] T013 [US2] `src/gatekeeper/storage.py`: событие `workflow_timed_out` в той же транзакции, что `execution_incident` и `capability_demoted`; `src/gatekeeper/execution.py` использует его при истечении срока.

## Phase 5: US3 — Подтверждение без сессии (P2)

### Тесты

- [X] T014 [US3] В `tests/test_workflow_tracker.py`: удалить сессию запуска до завершения run → после `tick()` `awaiting_confirmation`, `resume_state` записан, симулятор и уровни не изменены, событие `execution_awaiting_confirmation`; `POST /executions/{id}/confirm` с новой сессией → `verified_success`, событие `execution_confirmed` с подтвердившим; подтверждение без CSRF → 403, не в ожидании → 409; изменившийся CI при подтверждении → инцидент с понижением; `confirm_execution` с актором `agent:*` отвергается; `resolve` доступен для `awaiting_confirmation`.

### Реализация

- [X] T015 [US3] `src/gatekeeper/storage.py`: `await_confirmation(execution_id, from_state)` и `confirm_execution(execution_id, actor, session_hash)` (атомарно, `reject_agent_actor`, research R6–R7).
- [X] T016 [US3] `src/gatekeeper/execution.py` и `workflow_tracker.py`: перед изменяющим шагом проверять сессию запуска; при недействительной — `await_confirmation`. `confirm_workflow(...)` выполняет шаги с сессией подтверждающего до конечного состояния или `running`.
- [X] T017 [US3] `src/gatekeeper/app.py`: `POST /executions/{id}/confirm` по contracts/api.md.

## Phase 6: US4 — Продолжение после перезапуска (P2)

### Тесты

- [X] T018 [US4] В `tests/test_workflow_tracker.py`: операция в `running` с run ID и новое приложение поверх той же БД → событие `workflow_tracking_resumed`, после `tick()` — конечное состояние; истёкший за время простоя срок → `unverifiable`; `dispatching` без run ID → `dispatch_unknown` с понижением, dispatch не повторяется; операция без `deadline_at` (создана до миграции) получает срок от `timestamp`.

### Реализация

- [X] T019 [US4] `src/gatekeeper/workflow_tracker.py`: `recover(now)` (research R9); `src/gatekeeper/app.py` вызывает его в `lifespan` до старта потока.

## Phase 7: Интерфейс

- [X] T020 [P] `frontend/src/types.ts`, `frontend/src/api.ts`: новые поля `Execution`, `confirmExecution(id)`.
- [X] T021 `frontend/src/pages/RecommendationView.tsx`: для `running`/`verifying`/`sandbox_applied` опрашивать `GET /executions/{id}` раз в 5 с, показывать run ID и оставшееся время; для `awaiting_confirmation` — пояснение и кнопка «Подтвердить применение»; бейджи новых состояний в `AuditView.tsx`.

## Phase 8: Завершение

- [X] T022 [P] README: раздел «Необязательный учебный GitHub workflow» — фоновое ожидание, `GK_WORKFLOW_TIMEOUT`/`GK_WORKFLOW_POLL_SECONDS`, подтверждение, перезапуск.
- [X] T023 [P] `docs/HANDOFF.md`: пункт 3 «Таймаут workflow» закрыт фичей 004.
- [X] T024 Полный прогон: `pytest`, `npm run build`, `npm run lint`.
- [X] T025 Живой прогон `GK_LIVE_GITHUB_DISPATCH=true` (`tests/test_github_live.py`) на учебном репозитории — opt-in, на машине владельца.

## Dependencies

- Phase 1 → Phase 2 → US1 → US2; US3 и US4 зависят от US1 и не зависят друг от друга.
- Интерфейс (Phase 7) зависит от US1 и US3 (поля и `confirm`).

## Parallel Execution

- T001 и T002 параллельны.
- После US1: US3 (T014–T017) и US4 (T018–T019) можно вести параллельно — разные методы,
  но оба трогают `storage.py` и `workflow_tracker.py`, поэтому сливать по очереди.
- T020 параллельна T022–T023.

## Implementation Strategy

MVP — US1 + US2 (P1): запрос не держится, долгая очередь не понижает уровень. Затем
US3 и US4, интерфейс, документация, живой прогон.
