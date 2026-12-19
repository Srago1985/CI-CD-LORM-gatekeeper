# Implementation Plan: Демо-режим без GitHub

**Branch**: `005-demo-mode` | **Date**: 2026-12-19 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `specs/005-demo-mode/spec.md`

## Summary

Новый модуль `gatekeeper.demo` собирает обычное приложение (`create_app`) с имитацией
GitHub в памяти (`DemoWorld` + `DemoGitHub`) и фиксированными демо-настройками, добавляет
маршруты пульта `/demo/*` и запускает uvicorn на `127.0.0.1`. Интерфейс получает флаг
`demo` из `/ui-context`, показывает пометку об имитации и страницу пульта. Логика
gatekeeper (уровни, одобрения, исполнение, аудит) не меняется.

## Technical Context

**Language/Version**: Python 3.11+ (CI — 3.11), TypeScript (React SPA)

**Primary Dependencies**: FastAPI, uvicorn, React + Vite — новых зависимостей нет

**Storage**: SQLite во временном каталоге (или путь из `--db`); состояние имитации — в
памяти процесса под блокировкой

**Testing**: pytest через `TestClient` демо-приложения (`start_background_threads=False`,
`tick()` трекера вручную); frontend — `npm run build`, `npm run lint`; ручная проверка в
браузере (quickstart)

**Target Platform**: ноутбук выступающего, Windows и Linux

**Project Type**: web-service + SPA

**Constraints**: обычный запуск не может включить демо; пульт меняет только имитацию;
маршруты пульта под той же сессией и CSRF

**Scale/Scope**: один процесс, один демо-оператор

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Принцип | Проверка | Итог |
|---|---|---|
| I. Уровни LORM | Демо стартует с L3; повышение — только человеком через обычную страницу уровней; укорочен лишь период истории (настройка, которая уже есть) | ✅ |
| II. Явное одобрение | Одобрение и исполнение идут через неизменённые проверки; пульт не одобряет и не исполняет | ✅ |
| III. Доказательства | Имитация отдаёт факты в форме реального GitHub; интерфейс всегда показывает, что факты имитированы | ✅ |
| IV. Аудит | Аудит gatekeeper неизменён; действия пульта — это внешний мир, а не действия gatekeeper, и в аудит не пишутся (research R4) | ✅ |
| V. Понижение | Сбои пульта проходят через существующие пути понижения; именно это и демонстрируется | ✅ |
| Учебная среда | Демо не обращается к сети и не трогает учебный репозиторий | ✅ |

Post-design re-check: нарушений нет.

## Project Structure

### Documentation (this feature)

```text
specs/005-demo-mode/
├── spec.md
├── plan.md
├── research.md
├── contracts/api.md
├── quickstart.md
└── tasks.md
```

### Source Code (repository root)

```text
src/gatekeeper/
├── demo.py            # DemoWorld, DemoGitHub, demo_settings, create_demo_app, main
├── config.py          # Settings.demo (не читается из окружения)
└── app.py             # /ui-context отдаёт demo
frontend/src/
├── api.ts, types.ts   # UiContext.demo, вызовы /demo/*
├── components/Layout.tsx  # пометка «Демо» и ссылка на пульт
├── pages/DemoView.tsx     # пульт
└── App.tsx            # маршрут /demo/view
frontend/vite.config.ts    # прокси /demo
tests/test_demo.py
```
