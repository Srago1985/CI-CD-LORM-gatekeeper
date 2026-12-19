# Quickstart: Фоновое ожидание учебного workflow

## Автоматические тесты

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\test_workflow_tracker.py tests\test_end_to_end.py
```

Тесты вызывают `app.state.workflow_tracker.tick(now=...)` вручную: поток не
запускается (`start_background_threads=False`), время подменяется.

## Ручная проверка с живым GitHub (opt-in)

```powershell
$env:GK_WORKFLOW_DISPATCH_ENABLED = 'true'
$env:GK_WORKFLOW_TIMEOUT = '1800'
$env:GK_WORKFLOW_POLL_SECONDS = '5'
# плюс GK_WORKFLOW_REF, GK_WORKFLOW_SHA и основные переменные из README
.\.venv\Scripts\python.exe -m uvicorn gatekeeper.app:app --host 127.0.0.1 --port 8000
```

1. Одобрить деплой, запустить в режиме workflow: ответ приходит сразу, операция
   `running`, на странице виден run ID и оставшееся время.
2. Дождаться завершения: страница сама переходит к `verified_success`.
3. Повторить, но выйти из системы до завершения run: операция
   `awaiting_confirmation`, уровень deploy не изменился. Войти, нажать
   «Подтвердить» — `verified_success`.
4. Повторить, остановить uvicorn во время `running` и запустить снова: в аудите
   `workflow_tracking_resumed`, операция завершается сама.

Те же три сценария автоматизированы в opt-in тесте `tests\test_workflow_live.py`
(нужны `GK_LIVE_GITHUB_TEST=true`, `GK_LIVE_GITHUB_DISPATCH=true` и переменные из
README, раздел «Live-проверка»).
