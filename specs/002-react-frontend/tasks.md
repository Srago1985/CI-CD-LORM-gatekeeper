# Tasks: Проверка и доработка React-фронтенда

**Input**: [plan.md](./plan.md); базовая функциональность и API —
[001-release-gatekeeper](../001-release-gatekeeper/tasks.md).

**Формат**: `- [X] T101 [P?] Описание с путём`; `[P]` означает, что задача
не конфликтует по файлам и не зависит от других незавершённых задач того же этапа.

## Phase 1: Разблокировка тестов и сборки (P1)

- [X] T101 Обновить три падающих теста под SPA: `/view`-маршруты возвращают
  оболочку (200, `text/html`, ссылка на `/assets/`), данные проверяются через
  JSON API. Файлы: `tests/test_analysis_api.py`, `tests/test_approval_api.py`.
- [X] T102 [P] Удалить `src/gatekeeper/templates/` и зависимость `jinja2`
  из `pyproject.toml`; заменить package-data `templates/*.html` на
  `static/**`.
- [X] T103 [P] Явная проверка собранного фронтенда в `src/gatekeeper/app.py`:
  при отсутствии `static/index.html` — понятная ошибка запуска
  («соберите фронтенд: npm run build» или аналог), а не след StaticFiles.
- [X] T104 Обновить `.github/workflows/ci.yml`: шаг Node 24
  (`npm ci && npm run build` в `frontend/`) до `pip install`; затем pytest.
  Добавить `npm run lint` фронтенда.
- [X] T105 Подготовить коммит каталога `frontend/` (без `node_modules`;
  убедиться, что `frontend/.gitignore` исключает их) и добавить
  `src/gatekeeper/static/` в корневой `.gitignore` как артефакт сборки.

## Phase 2: Регрессии поведения (P2)

- [X] T106 Отдавать SPA-оболочку на `GET /recommendations/{id}/view`,
  `/capabilities/view`, `/audit/view` без требования сессии в
  `src/gatekeeper/app.py`; защита данных остаётся на JSON-маршрутах.
  Тест: прямой GET без cookie возвращает 200 и оболочку, JSON-маршрут — 401.
- [X] T107 Добавить `GET /ui-context` в `src/gatekeeper/app.py`:
  `repository`, `environment`, `workflow_dispatch_enabled`; тест на состав
  ответа и отсутствие секретов.
- [X] T108 Использовать `/ui-context` во фронтенде: реальные значения в
  `frontend/src/components/Layout.tsx`; в
  `frontend/src/pages/RecommendationView.tsx` выбор «С учебным GitHub
  workflow» показывать только при включённом режиме и не для отката.
- [X] T109 [P] Исправить `frontend/src/pages/CapabilityView.tsx`: ивритская
  «ו» в «Неопределённая»; вызывать `setPromoLoading(true)` перед запросом.
- [X] T110 [P] `frontend/src/pages/RecommendationView.tsx`: результат
  выполнения не скрывать по таймеру; после выполнения перечитывать decision
  (обновлять `consumed`).
- [X] T111 [P] Добавить favicon в `frontend/public/` и ссылку в
  `frontend/index.html`.

## Phase 3: Мелочи и гигиена (P3)

- [X] T112 [P] Заменить `<a href>` на `<Link>` для внутренних переходов в
  `frontend/src/pages/Home.tsx`, `CapabilityView.tsx`, `Layout.tsx`.
- [X] T113 [P] Вынести `SessionProvider` из `frontend/src/hooks/useSession.tsx`
  в отдельный файл (предупреждение oxlint react-refresh).
- [X] T114 [P] `import.meta.dirname` вместо `__dirname` в
  `frontend/vite.config.ts`.

## Phase 4: Документация и проверка

- [X] T115 Обновить `README.md` и `specs/001-release-gatekeeper/quickstart.md`:
  сборка фронтенда (`npm ci && npm run build`), порядок запуска, упоминание
  SPA вместо шаблонов.
- [X] T116 Полная проверка: `npm run lint` и `npm run build` в `frontend/`;
  полный `pytest` (155 passed); ручной браузерный прогон: вход, анализ,
  рекомендация, одобрение, выполнение, уровни, журнал, прямые ссылки без входа.

## Dependencies & Execution Order

```text
T101–T105 (Phase 1) → T106–T111 (Phase 2) → T112–T114 (Phase 3) → T115–T116
```

- T104 зависит от T105 (frontend должен быть в репозитории до сборки в CI).
- T108 зависит от T107; T106 и T107 — один файл `app.py`, последовательно.
- Пересборка `static/` нужна после любых изменений фронтенда перед T116.
- Коммит и push — отдельным решением оператора после T116.
