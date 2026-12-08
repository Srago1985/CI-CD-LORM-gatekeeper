# Quickstart: React-фронтенд для CI/CD Release Gatekeeper MVP

Учебный режим: бэкенд — локальный FastAPI на loopback, фронтенд — React SPA (React 19, TypeScript, Vite 8, react-router 7), собранный в `src/gatekeeper/static/`. Jinja2-шаблоны удалены; данные защищены на JSON-маршрутах.

## Подготовка

1. Установите Python 3.11+ и Node.js 24.
2. Перейдите в `frontend/`, установите зависимости и соберите фронтенд:

```bash
cd frontend
npm ci
npm run build
```

3. Вернитесь в корень репозитория. Установите зависимости Python:

```bash
pip install ".[dev]"
```

4. Задайте переменные окружения из [`README/../../README.md`](README.md), включая оба порога повышения (`GK_PROMOTION_MIN_COUNT`, `GK_PROMOTION_MIN_PERIOD_SECONDS`) и пароль/токен вне репозитория. Не сохраняйте секреты в репозитории.

5. Убедитесь, что `src/gatekeeper/static/index.html` существует (артефакт шага `npm run build`). Приложение при запуске проверит его наличие и выдаст понятную ошибку, если сборки нет.

## Запуск

Запустите приложение только на loopback:

```bash
.\.venv\Scripts\python.exe -m gatekeeper.app
```

Откройте `http://127.0.0.1:8000`.

## Проверки

```powershell
# Фронтенд: линтинг и сборка
cd frontend
npm run lint
npm run build

# Бэкенд: полный набор тестов
cd ..
.\.venv\Scripts\python.exe -m pytest -q
```

Ожидается **155 passed**. Автоматические тесты используют контролируемый GitHub-клиент, а не реальный GitHub. Явно opt-in live-проверки учебного репозитория описаны в `specs/001-release-gatekeeper/quickstart.md` (§«Проверки»).

## Отличия от предыдущего UI

- Маршруты `/recommendations/{id}/view`, `/capabilities/view`, `/audit/view` отдают SPA-оболочку без требования сессии (200, `text/html`); защита данных остаётся на JSON-маршрутах (401 без сессии).
- Добавлен `GET /ui-context` с полями `repository`, `environment`, `workflow_dispatch_enabled` без секретов.
- Выбор «С учебным GitHub workflow» виден только при включённом `GK_WORKFLOW_DISPATCH_ENABLED` и не для действия отката.
- `templates/` и зависимость `jinja2` удалены; `static/**` добавлен в `package-data`.
- Внутренние переходы используют `<Link>` вместо `<a href>`; добавлен `favicon`; исправлена опечатка в «Неопределённая»; индикатор загрузки работает.

## Примечания

- `frontend/` коммитится в репозиторий без `node_modules`; `src/gatekeeper/static/` — артефакт сборки, исключён из Git.
- CI выполняет шаг Node (`npm ci && npm run build` в `frontend/`) до `pip install`.
- Строгой атомарности между GitHub и SQLite нет; не использовать в production. Цель — учебная среда, уровни L0–L4.
