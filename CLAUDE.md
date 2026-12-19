# CLAUDE.md

Учебный CI/CD release gatekeeper по LORM (FastAPI + SQLite + React). Основная
ветка — `main` (с 19.12.2026 в неё слита бывшая рабочая ветка
`local-execution-authority`); изменения ведутся через ветки и PR в `main`.

Текущее состояние, решения, найденные баги и открытые задачи:
@docs/HANDOFF.md

## Правила

- Пиши пользователю по-русски.
- Конституция `.specify/memory/constitution.md` обязательна: агент/LLM никогда
  не одобряет, не исполняет, не повышает уровень и не делает `resolve`;
  понижение автоматическое, повышение только человеком.
- Новые фичи ведутся через Spec Kit: `specs/NNN-*/` (spec, plan, tasks);
  шаги команд — в `.github/skills/speckit-*`.
- Python-зависимости ставятся только с `-c constraints.txt`; после правки
  `pyproject.toml` перегенерируй файл командой из его заголовка (uv).
- Пользователь на Windows/PowerShell: давай команды для PowerShell и пути через `\`.

## Проверка

```powershell
cd frontend; npm ci; npm run build; npm run lint; cd ..
.\.venv\Scripts\python.exe -m pytest -q
```

Демо без GitHub и сети: `.\.venv\Scripts\python.exe -m gatekeeper.demo` (фича 005).

Live-тесты (`tests/test_github_live.py`, `tests/test_workflow_live.py`,
`tests/test_ollama_live.py`) — только opt-in через переменные `GK_LIVE_*`.
