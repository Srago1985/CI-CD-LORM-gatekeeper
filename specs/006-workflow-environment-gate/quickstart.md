# Quickstart: фича 006

## Автотесты

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests\test_workflow_gate.py tests\test_demo.py
```

## Демо

```powershell
.\.venv\Scripts\python.exe -m gatekeeper.demo
```

1. Повысьте deploy до L4, одобрите `release-2`, выполните в режиме workflow.
2. В «Результат выполнения» run сначала «на паузе у окружения», затем gatekeeper его одобряет;
   в журнале `workflow_gate_approved`.
3. На пульте выберите «Подменить следующий run: чужой SHA workflow», снова одобрите и выполните:
   операция `blocked`, `workflow_gate_rejected`, deploy остаётся L4.

## Живая проверка (после релиза `training-v2`)

```powershell
$env:GK_WORKFLOW_REF = 'refs/tags/training-v2'
$env:GK_WORKFLOW_SHA = '<SHA коммита тега training-v2>'
$env:GK_LIVE_GITHUB_TEST = 'true'; $env:GK_LIVE_GITHUB_DISPATCH = 'true'
.\.venv\Scripts\python.exe -m pytest -q tests\test_workflow_live.py
```

Ожидается `verified_success`; в GitHub у run одобрение с комментарием `gatekeeper operation N`.
