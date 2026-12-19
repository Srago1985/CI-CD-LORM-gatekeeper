# Tasks: Демо-режим без GitHub

**Input**: [spec.md](./spec.md), [plan.md](./plan.md), [research.md](./research.md),
[contracts/api.md](./contracts/api.md), [quickstart.md](./quickstart.md) и конституция.

**Тестирование**: тесты пишутся до реализации и сначала падают; фоновые потоки в тестах
выключены, трекер продвигается `tick()`.

**Статус реализации**: T001–T015 выполнены 2026-12-19. Отличия от плана: перезапуск CI
до выполнения даёт не `blocked`, а отказ 409 ещё до резервирования и dispatch (снимок не
совпадает с одобренным); выключенный GitHub при анализе даёт не ошибку, а задержку с
проверкой `unknown` — так уже работал анализ. T015: сценарий quickstart пройден в headless
Chrome против `python -m gatekeeper.demo`; правило истории требует интервала между первой
и последней рекомендацией не меньше периода, это уточнено в quickstart.

**Формат**: `- [X] T001 [P?] [USn?] Описание с путём`.

## Phase 1: Фундамент

- [X] T001 Тест: демо-приложение без переменных `GK_*`, `/ui-context` → `demo: true`, вход `demo`; обычное приложение → `demo: false` и `/demo/state` 404 (`tests/test_demo.py`)
- [X] T002 `Settings.demo` (не из окружения) и поле `demo` в `/ui-context` (`src/gatekeeper/config.py`, `src/gatekeeper/app.py`)
- [X] T003 `DemoWorld`, `DemoGitHub`, `demo_settings`, `create_demo_app`, `main` (`src/gatekeeper/demo.py`)

## Phase 2: US1 — запуск одной командой (P1)

- [X] T004 [US1] Тест: анализ демо-коммитов (зелёный → deploy, упавший → delay, выполняющийся → delay) без сети (`tests/test_demo.py`)
- [X] T005 [US1] CLI: `--port`, `--db`, временная БД по умолчанию, вывод адреса и учётных данных, host только `127.0.0.1` (`src/gatekeeper/demo.py`)

## Phase 3: US2 — лестница и понижение (P1)

- [X] T006 [US2] Тесты: после повышения человеком run «провал» → `failed` + L3; «подменённый артефакт» → `unverifiable` + L3; перезапуск CI во время run → `incident` + L3; перезапуск CI до выполнения → 409 до dispatch, L4 сохранён; успех → `verified_success` (`tests/test_demo.py`)
- [X] T007 [US2] Маршруты пульта `/demo/*` с сессией и CSRF (`src/gatekeeper/demo.py`)

## Phase 4: US3 — слепота (P2)

- [X] T008 [US3] Тесты: GitHub выключен → анализ даёт задержку с `unknown`; run при выключенном GitHub остаётся `running`, после включения завершается (`tests/test_demo.py`)

## Phase 5: US4 — управление run (P3)

- [X] T009 [US4] Тест: автозавершение через N секунд и ручное завершение; повторное завершение → 409; неизвестный run → 404 (`tests/test_demo.py`)

## Phase 6: Интерфейс

- [X] T010 [P] Типы и API пульта (`frontend/src/types.ts`, `frontend/src/api.ts`)
- [X] T011 Пометка «Демо» и ссылка на пульт (`frontend/src/components/Layout.tsx`)
- [X] T012 Страница пульта и маршрут (`frontend/src/pages/DemoView.tsx`, `frontend/src/App.tsx`), прокси `/demo` (`frontend/vite.config.ts`)

## Phase 7: Завершение

- [X] T013 README (раздел «Демо-режим»), HANDOFF, CLAUDE.md
- [X] T014 Полный pytest, сборка и lint фронтенда
- [X] T015 Ручная проверка сценария quickstart в браузере
