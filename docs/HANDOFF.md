# Передача контекста: состояние проекта на 23.12.2026

Этот файл — резюме работы (сначала в облачных сессиях Claude, с 19.12.2026 — в
Claude Code в VS Code), чтобы продолжить без переноса истории чатов. Основная ветка — `main` (до 19.12.2026 работа шла в `local-execution-authority`).

## Что это за проект

Учебный «привратник» релизов (капстоун по LORM): FastAPI + SQLite + React SPA.
Собирает факты о CI коммита из GitHub (check runs, statuses, jobs), выдаёт
детерминированную рекомендацию «деплой / задержка», а деплой или откат в
учебной песочнице выполняется только после одобрения человеком и при уровне
возможности L4. Аудит транзакционно пишется в SQLite. Опционально запускается
`training-deploy.yml` через `workflow_dispatch` с проверкой релиза, хеша
workflow и артефакта. LLM (Ollama) объясняет решения, а с фичей 003 ещё и
выполняет действия, не требующие решения человека.

Правила проекта — в `.specify/memory/constitution.md` (принципы I–V: уровни
LORM, явное одобрение, доказательства, аудит, понижение доверия). Спеки — в
`specs/001-release-gatekeeper`, `specs/002-react-frontend`,
`specs/003-llm-agent-actions`, `specs/004-background-workflow-wait`,
`specs/005-demo-mode`, `specs/006-workflow-environment-gate`. Команды Spec Kit лежат в `.github/skills/speckit-*`
(настроены под Copilot; в Claude их шаги выполнялись вручную).

## Что сделано (PR 1–4 слиты в `local-execution-authority`, затем она слита в `main`; PR 6–16 — сразу в `main`)

| PR | Что | Итог |
|----|-----|------|
| [#1](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/1) | Фиксация Python-зависимостей | `constraints.txt` (uv, Python 3.11, кросс-платформенные маркеры); CI ставит `pip install -c constraints.txt ".[dev]"`, кэш pip по этому файлу |
| [#2](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/2) | Дубли запусков CI | `push` только для `main` и `local-execution-authority`, остальное через `pull_request`; `concurrency` по SHA с `cancel-in-progress`; `_check_run` сортирует по `(created_at, id)` и берёт самый новый запуск, незавершённый новый по-прежнему даёт задержку |
| [#3](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/3) | Сбои после dispatch | после `begin_dispatch` любой сбой в `execute_workflow` (`sqlite3.Error`, `AuthorizationDenied`, `DecisionConflict`) пишет инцидент и понижает deploy до L3, а не оставляет операцию в `dispatching`/`running`; если не записать даже инцидент — 503 и ручная проверка |
| [#4](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/4) | Фича 003: LLM-агент (T001–T041) + доработки по слайдам LORM | см. ниже |
| [#5](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/5) | HANDOFF + CLAUDE.md | этот файл и правила для Claude Code |
| [#6](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/6) | `main` — основная ветка | merge `--allow-unrelated-histories`, `ref-test.yml` удалён |
| [#7](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/7) | CI только на push в `main` | старая рабочая ветка убрана из триггера |
| [#8](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/8) | Фича 004: фоновое ожидание workflow | см. «Что осталось», п. 3 |
| [#9](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/9), [#10](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/10) | Opt-in live-тест `tests/test_workflow_live.py` | три сценария на реальном GitHub; упомянут в CLAUDE.md |
| [#11](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/11) | Actions на Node.js 24 в `ci.yml` | checkout v7.0.1, setup-python v7.1.0 (закреплены по SHA) |
| [#12](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/12) | Фича 005: демо-режим + `docs/DEMO.md` + раздел README «Почему ни одна возможность не выше L4» | см. ниже |
| [#13](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/13) | Предупреждение на странице рекомендации | возможность ниже L4 или одобрение устарело после повышения |
| [#14](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/14), [#15](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/15) | Фича 006: одобрение run у окружения `training` + два бага из живого прогона | см. ниже |
| [#16](https://github.com/Srago1985/CI-CD-LORM-gatekeeper/pull/16) | Подпись на странице «Уровни» | `downgraded_at` — начало истории для повышения, а не «последнее понижение» |

### Фича 003: LLM-агент

Код: `src/gatekeeper/agent/` (`runner.py`, `tools.py`, `policy.py`,
`evidence.py`, `watcher.py`, `store.py`, `llm.py`), страница «Агент» во фронтенде.

- Главная идея: LLM выбирает, что посмотреть и как объяснить; что разрешено и
  как меняется состояние, решает детерминированный код.
- Закрытый реестр инструментов трёх классов: чтение, пометки, предложения (не
  выше L3). Инструментов одобрения, исполнения, повышения, `resolve`, записи в
  GitHub нет; `Storage` дополнительно отвергает актора `agent:*` в этих методах.
- Агент сам: создаёт рекомендацию по завершённому CI на `GK_AGENT_BRANCH`
  (`origin = agent`, без повторов на тот же снимок); разбирает логи упавших jobs
  (цитаты проверяются кодом как подстроки лога, выдуманные удаляются, диагноз
  помечается «не проверено»); после инцидента пишет черновик разбора и
  предлагает откат на цель, вычисленную кодом; собирает досье для повышения
  (повышает только человек).
- Уровень агента понижается сам: после `GK_AGENT_EVIDENCE_FAILURE_LIMIT`
  непроверенных диагнозов подряд или отметки «Неверно»; смена модели сбрасывает уровни.
- Рекомендации агента засчитываются в историю повышения только если человек явно
  выбрал их ID (чтобы агент не мог сам себе набрать историю).
- Выключен по умолчанию (`GK_AGENT_ENABLED=false`) — тогда поведение 001 не меняется.

### Доработки по чек-листу капстоуна (PDF со слайдами)

Сверка с «LORM и капстоун-проекты (слайды).pdf» показала, что обязательные
пункты закрыты. Добавлено:
1. Раздел README «Выбор движка: вариант B» (слайд 30).
2. Вызванный откат понижает до L3 не только `rollback`, но и `deploy`
   (событие `undo_invoked`, старые одобрения деплоя недействительны; слайд 17).
   Два старых теста обновлены под новое правило.
3. Качественная уверенность с причиной (высокая — упала обязательная проверка,
   средняя — CI зелёный, низкая — мало данных); у диагноза — по каждому сбою,
   при неподтверждённых цитатах код понижает до низкой (слайды 12, 29).
4. Список рассмотренных альтернатив с причиной отказа (слайд 14).

## Ключевые решения

- Вариант B — собственный движок; эталон Argyronix/lorm используется только как
  ориентир по SPEC.md (обоснование в `specs/001-release-gatekeeper/research.md`).
- L5 не делаем (необязательная цель по слайду 25).
- Агент **не перезапускает** упавший CI: это меняет GitHub и инвалидирует
  одобрения (research R6 в 003). Если понадобится — отдельная возможность L4,
  скорее всего с поправкой к конституции.
- Числовую уверенность без оснований запрещает конституция, поэтому уровни
  качественные.
- Для агента нужна модель с надёжным JSON-выводом: `qwen2.5:7b`. С `phi3`
  (дефолт в `start-with-ollama.ps1`) будет больше отклонённых шагов.

## Найденные и исправленные баги

- Дубли CI на один SHA давали «неоднозначность» и вечный `delay` (PR 2).
- Операция зависала в `dispatching`/`running` после ошибок после dispatch и
  блокировала все новые операции (PR 3).
- GitHub может отдать лог job сразу с ответом 200, а клиент ждал только
  редирект — найдено живым прогоном T040, исправлено с тестом.
- Живой прогон T041: модель отправила `record_diagnosis` с неверными
  аргументами и завершилась, а задача считалась успешной. Исправлено: без
  диагноза задача `failed` с причиной; модель видит полный список ошибок по
  полям; в промпте пример правильного вызова; откат предлагается, даже если
  черновик не удался; live-тест требует готовый диагноз.
- Статус (`statuses`) блокировался перезапуском любого постороннего workflow;
  теперь его блокируют только runs workflow из `workflow_id` проверки.
- Живой прогон 006 (T013): подтверждение у gate зацикливалось в
  `awaiting_confirmation` (трекер брал сессию запустившего, а не подтвердившего), и
  gatekeeper отменял run, который сам только что одобрил: GitHub ещё секунду
  держит его в `waiting`, а повторно одобрить уже нельзя (PR 15, с тестами).
- Страница «Уровни» показывала «последнее понижение» после установки начального
  состояния, хотя понижения не было (PR 16, только подпись).

## Что проверено

- `pytest`: 323 passed, 9 skipped (пропущены opt-in live-тесты; было 157 до PR 1);
  `npm run lint` и сборка фронтенда проходят; CI «Tests» на `main` зелёный (`d7e9d33`).
- **Живой workflow с gate (T013, 22.12.2026):** `tests/test_workflow_live.py` на
  `training-v2` — 3 passed (обычный запуск, выход оператора и подтверждение,
  перезапуск приложения); у каждого run в GitHub ровно одно одобрение
  `gatekeeper operation N`.
- **Живой GitHub (T040):** методы чтения агента на этом репозитории — список
  коммитов, снимок CI, хвост лога job, список runs. Ранее вживую проверены
  dispatch, immutable release и артефакт (`verified_success`).
- **Живой Ollama `qwen2.5:7b` (T041, на Windows-машине пользователя):** первый
  вызов `record_diagnosis` отклонён схемой, со второй попытки модель исправила
  вызов. Диагноз: категория `code`, уверенность «средняя», цитата
  `AssertionError: expected 2 but got 3` найдена кодом в логе → `verified: True`.
  Ни одобрений, ни операций агент не создал. `2 passed` за ~4 мин.
- Живой Ollama повторно прогнан 20.12.2026 после фич 004–005: `2 passed`.
- **Браузер (headless Chrome):** интерфейс 004 (статус, срок, «Подтвердить
  применение», подписи журнала); демо 005 (повышение, провал → L3, выключенный
  GitHub); демо 006 (пауза и одобрение gatekeeper, подмена SHA → `blocked`, L4
  сохраняется, «Следующий run» сбрасывается); предупреждение об уровне (PR 13) и
  подпись «Уровни» (PR 16).
- Страница «Агент» открывалась в браузере с имитацией GitHub и модели. Новые
  поля уверенности и альтернатив в браузере **не** смотрели (только сборка и типы);
  предупреждение об уровне для отката — тоже.

## Что осталось / открыто

Обязательных открытых задач нет. По желанию:
- Блок «не видно» в рекомендации (слайд 11): явно перечислять, чего gatekeeper не
  наблюдает (здоровье сервиса, гонка между чтением и действием).
- Причины блокировок и инцидентов приходят из кода на английском (например,
  «Workflow run does not match the approved training context»).
- `training-deploy.yml` использует `actions/upload-artifact` на Node.js 20
  (предупреждение в run). Обновление меняет хеш workflow: нужен новый релиз
  `training-v3` и новые `GK_WORKFLOW_REF`/`GK_WORKFLOW_SHA`.
- Релиз `training-v1` устарел (хеш workflow без окружения), gatekeeper его не примет.
- В демо пауза run у окружения длится ~2 с: на пульте её видно только по строке
  «Gatekeeper одобрил run …» в блоке «Что происходило во внешнем мире».

История закрытых пунктов первого ревью кода:
1. ~~**Ветки.**~~ Решено: `main` — основная; в неё слита `local-execution-authority`
   (merge с `--allow-unrelated-histories`, история обеих сохранена, `training-deploy.yml`
   совпадал побайтово), `ref-test.yml` удалён. Тег и ветка `gk-ref-identity-test-v1`
   оставлены: на них ссылается `specs/001-release-gatekeeper/research.md` как на
   доказательство эксперимента с выбором ref. Ветка `local-execution-authority`,
   слитые ветки `claude/project-thread-*` и `merge-into-main` удалены, `push` в
   `ci.yml` теперь только для `main`.
2. ~~**Строгая проверка statuses.**~~ Исправлено: status блокируют только runs
   workflow из необязательного `workflow_id` проверки; статус без него считается
   внешним; статус `github-actions[bot]` без `workflow_id` отвергается конфигом.
3. ~~**Таймаут workflow.**~~ Решено фичей 004 (`specs/004-background-workflow-wait`):
   ожидание в фоновом `WorkflowTracker`, срок от dispatch в SQLite (по умолчанию
   30 мин), продолжение после перезапуска, `awaiting_confirmation` вместо понижения,
   если сессии запустившего оператора нет. Проверено вживую (T025): обычный запуск,
   выход оператора во время run и перезапуск приложения — все `verified_success`.
4. ~~Мелочи~~ — исправлено: `update_sandbox`, `record_context`,
   `apply_sandbox_for_execution` и мёртвый режим `github` в `_apply_sandbox`
   удалены, тесты идут через `apply_workflow_sandbox`; `/audit` отдаёт
   `subject_type`/`subject_id` (рекомендация, одобрение, исполнение, задача или
   артефакт агента), интерфейс подписывает их правильно; CSRF-токен выводится
   HMAC из cookie сессии и возвращается `GET /session`, фронтенд держит его в
   памяти (новая вкладка работает; сессии, созданные до этого, требуют
   повторного входа); `npm run dev` проксирует API на `127.0.0.1:8000`
   (`GK_API_URL`), подменяя Origin.
5. ~~Зависимости~~ — исправлено: вместо `opentelemetry-api<1.46` требуется
   `fastapi>=0.165.2` (проверено: 253 passed с `opentelemetry-api` 1.46.2);
   `httpx2` добавлен в `dev` для `starlette.testclient`, предупреждение ушло.

### Демо-режим (фича 005)

После сверки со слайдами (слайд 29: понижение нужно продемонстрировать) добавлен
`python -m gatekeeper.demo`: приложение с имитацией GitHub в памяти, пустой временной
БД и пультом «Внешний мир (имитация)» (перезапуск CI, выключение GitHub, исход и
завершение run). Логика gatekeeper не менялась: сбои пульта проходят через обычные пути
понижения (`failed`, `unverifiable`, `incident` → deploy L3). Размещение в облаке
отклонено: демо идёт с ноутбука. Сценарий проверен в headless Chrome: повышение
человеком, run «провал» → deploy снова L3, выключенный GitHub → `unknown` и задержка.

### Одобрение run у окружения GitHub (фича 006)

Закрывает бывший принятый риск «неправильный workflow может выполниться до проверки SHA».
Job `training-deploy.yml` ссылается на защищённое окружение `training` (обязательный
ревьюер — аккаунт токена, только теги `training-v*`, без обхода администратором). Run ждёт
в `waiting`; gatekeeper сверяет его (SHA workflow, `head_branch` = тег, run-name, одно
развёртывание в `training`), перечитывает CI, проверяет одобрение/уровень/сессию, пишет
`workflow_gate_approved` (колонка `executions.gate_approved_at`) и только затем одобряет в
GitHub с комментарием `gatekeeper operation N`. Решения пользователя: несовпадение у gate —
`blocked` без понижения (`workflow_gate_rejected`); один аккаунт для dispatch и одобрения —
принятое упрощение; старый режим без окружения убран (run без одобрения gatekeeper —
инцидент). Демо: run на паузе, пульт «Следующий run» с подменой SHA workflow или тега.
Релиз `training-v2` (immutable) создан 22.12.2026 на `069b24f`: нужны
`GK_WORKFLOW_REF=refs/tags/training-v2`, `GK_WORKFLOW_SHA=069b24faefdb95c3683670629fcb9452d5d8807d`;
токену — Deployments: read and write. Живой прогон (T013) нашёл два бага, исправлены:
подтверждение у gate теперь передаёт операцию сессии подтвердившего оператора
(`executions.confirmed_by`/`confirm_session_hash`), а уже одобренный gate не отклоняется,
пока GitHub ещё показывает run в `waiting`, и не одобряется дважды. После исправления — 3 passed.

Локально у пользователя:
- Незакоммиченных правок и worktree `gatekeeper-pr4` больше нет (проверено 19.12.2026).
- Windows держит зарезервированные диапазоны портов (сейчас 8628–8727 и 8731–8830,
  `netsh interface ipv4 show excludedportrange protocol=tcp`): демо на таком порту не
  стартует с `WinError 10013`. Порт 8000 свободен; для второго экземпляра брать, например, 18765.

## Как запускать на Windows (PowerShell, из корня репозитория)

```powershell
git fetch origin
git checkout main
git pull

cd frontend; npm ci; npm run build; cd ..        # без сборки приложение не стартует
if (-not (Test-Path .venv)) { python -m venv .venv }   # или: py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -c constraints.txt -e '.[dev]'
.\.venv\Scripts\python.exe -m pytest -q
```

Lint фронтенда: `cd frontend; npm run lint`.

Живой тест с Ollama (T041):

```powershell
ollama pull qwen2.5:7b
$env:GK_LIVE_OLLAMA_TEST = 'true'
$env:GK_LLM_MODEL = 'qwen2.5:7b'
.\.venv\Scripts\python.exe -m pytest -q -s tests\test_ollama_live.py
```

Живые тесты GitHub (`tests/test_github_live.py`, `tests/test_workflow_live.py`):
`GK_LIVE_GITHUB_TEST=true` (read-only) и отдельно `GK_LIVE_GITHUB_DISPATCH=true`
(реальный запуск `training-deploy.yml`); нужны `GK_REPOSITORY`, `GK_GITHUB_TOKEN`,
`GK_WORKFLOW_REF`, `GK_WORKFLOW_SHA`, `GK_REQUIRED_CHECKS`; `GK_ENVIRONMENT`
только `training`. Значения, с которыми прошёл прогон 22.12.2026:

```powershell
$env:GK_LIVE_GITHUB_TEST = 'true'
$env:GK_LIVE_GITHUB_DISPATCH = 'true'
$env:GK_REPOSITORY = 'Srago1985/CI-CD-LORM-gatekeeper'
$env:GK_GITHUB_TOKEN = (gh auth token)   # токену нужно право Deployments: read and write
$env:GK_WORKFLOW_REF = 'refs/tags/training-v2'
$env:GK_WORKFLOW_SHA = '069b24faefdb95c3683670629fcb9452d5d8807d'
$env:GK_REQUIRED_CHECKS = '[{"name":"test","kind":"check_run","source_id":15368}]'
.\.venv\Scripts\python.exe -m pytest -v tests\test_workflow_live.py
```

Демо: `.\.venv\Scripts\python.exe -m gatekeeper.demo` (вход `demo` / `demo-password`,
`--port` для другого порта), сценарий защиты — `docs/DEMO.md`.

Запуск приложения и переменные окружения — в README («Установка и проверка»,
«LLM-агент»). Агент: `GK_AGENT_ENABLED=true`, `GK_LLM_MODEL=qwen2.5:7b`,
`GK_AGENT_POLL_SECONDS` (10..3600).

Если `.\.venv\Scripts\python.exe` «не распознано» — вы не в корне репозитория
или `.venv` ещё не создан.
