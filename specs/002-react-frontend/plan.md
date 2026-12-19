# Plan: Проверка и доработка React-фронтенда

**Входные данные**: добавленный вне Spec Kit каталог `frontend/` (React 19,
TypeScript, Vite 8, react-router 7), изменённый `src/gatekeeper/app.py`
(SPA вместо Jinja2-шаблонов), собранный `src/gatekeeper/static/`.
Запрос: проверить фронтенд, исправить при необходимости, доработать интерфейс.

## Результаты проверки

**Работает**: сборка `tsc -b && vite build` и `oxlint` проходят; все вызовы
API совпадают с маршрутами бэкенда; CSRF-токен и cookie-сессия используются
корректно; обязательные подтверждения (одобрение, риск workflow, разбор)
воспроизведены; 152 из 155 тестов бэкенда проходят.

**P1 — блокирует CI и установку**:

1. Три теста падают: `test_analysis_api.py::test_analysis_and_recommendation_are_persisted_with_evidence`,
   `test_approval_api.py::test_decision_is_recorded_once_and_execution_is_blocked_at_l3`,
   `test_approval_api.py::test_rollback_requires_its_own_recommendation_and_approval` —
   проверяют содержимое удалённых Jinja2-страниц `/view`.
2. `frontend/` и `static/` не в Git; CI выполняет `pip install ".[dev]"`
   (не editable), а `[tool.setuptools.package-data]` не включает `static` —
   приложение в CI не создастся (обязательный `StaticFiles`).
3. Мёртвый код: `templates/*.html`, зависимость `jinja2`, package-data
   `templates/*.html`.

**P2 — регрессии поведения и UX**:

4. `GET /audit/view`, `/capabilities/view`, `/recommendations/{id}/view`
   требуют сессию для выдачи самой SPA-оболочки: прямая ссылка без входа
   возвращает 401 JSON вместо страницы со входом.
5. Контекст UI потерян: репозиторий и окружение показываются как «—»;
   выбор «С учебным GitHub workflow» виден всегда — даже при выключенном
   `GK_WORKFLOW_DISPATCH_ENABLED` и для отката (бэкенд корректно отказывает,
   но прежний UI скрывал недоступный режим).
6. Ошибки `CapabilityView`: буква иврита «ו» в слове «Неопределённая»;
   `setPromoLoading(true)` не вызывается — индикатор не работает.
7. `RecommendationView`: результат выполнения (номер и состояние операции)
   исчезает через 4 секунды; `decision.consumed` не обновляется после
   выполнения — кнопка «Выполнить» остаётся активной.
8. Отсутствует favicon: `GET /favicon.ico` попадает в SPA-fallback.

**P3 — мелочи**: `<a href>` вместо `<Link>` (полная перезагрузка);
предупреждение oxlint о `useSession`; `__dirname` в `vite.config.ts`.

## Решения

| № | Решение |
|---|---|
| 1 | Обновить три теста: `/view` возвращает оболочку SPA (200, `text/html`, ссылка на `/assets/`), данные проверяются через JSON API (уже покрыто соседними утверждениями тех же тестов) |
| 2 | Закоммитить `frontend/` (без `node_modules`); `src/gatekeeper/static/` оставить вне Git как артефакт сборки; CI: шаг Node (`npm ci && npm run build` в `frontend/`) до `pip install`; добавить `static/**` в package-data; при отсутствии собранного фронтенда — понятная ошибка запуска «соберите фронтенд: npm run build» |
| 3 | Удалить `templates/` и зависимость `jinja2` |
| 4 | Отдавать SPA-оболочку на `*/view` без требования сессии — защита данных остаётся на JSON-маршрутах; React показывает форму входа |
| 5 | Новый `GET /ui-context`: `repository`, `environment`, `workflow_dispatch_enabled` (та же информация была на старой главной без входа; сервер только loopback); Layout показывает контекст, выбор режима workflow виден только при включённом режиме и не для отката |
| 6–7 | Исправить опечатку и индикатор; результат операции сохранять на странице до ухода; после выполнения перечитывать decision |
| 8 | Добавить favicon в `frontend/public` |
| 9 | `<Link>` вместо `<a>`, вынести `SessionProvider` в отдельный файл, `import.meta.dirname` |

## Вне области

Vitest/компонентные тесты фронтенда (интерфейс покрыт сквозными тестами API;
отдельные тесты UI — возможное развитие), SSR, дизайн-система, i18n.

## Проверка

`npm run lint` и `npm run build` в `frontend/`; полный `pytest` (155 должны
пройти); ручная проверка в браузере: вход, анализ, рекомендация, одобрение,
выполнение, уровни, журнал, прямые ссылки без входа; CI зелёный после пуша.
