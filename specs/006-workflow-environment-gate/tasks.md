# Tasks: Одобрение запуска workflow через окружение GitHub

- [X] T001 Спецификация, research, plan, data-model, контракт, quickstart
- [X] T002 Тесты gate (`tests/test_workflow_gate.py`): одобрение, повтор, отклонение по каждому
  несовпадению, срок до gate, обход gate, сверка одобрений, сессии нет, гонка
- [X] T003 Обновить имитации GitHub в тестах (пауза `waiting`, одобрение)
- [X] T004 `storage.py`: `gate_approved_at`, `approve_workflow_gate` (повторный вызов перепроверяет;
  отдельный `check_workflow_gate` не понадобился), `reject_workflow_gate`
- [X] T005 `github_client.py`: четыре метода, протокол, новый хеш workflow, тесты клиента
- [X] T006 `execution.py`: `head_branch`, подшаг gate, срок до gate
- [X] T007 `training-deploy.yml`: `environment: training`
- [X] T008 Демо: пауза, одобрение, отклонение, подмена run; пульт во фронтенде
- [X] T009 Фронтенд: статус «на паузе у окружения», тексты режима workflow
- [X] T010 Live-тест: проверка одобрения в GitHub (код готов; прогон — в T013)
- [X] T011 README, HANDOFF, docs/DEMO.md
- [X] T012 Полный pytest, сборка и lint
- [X] T013 Релиз `training-v2` и живой прогон (с согласия пользователя). Релиз создан
  22.12.2026 на `069b24f` (immutable). Первые прогоны нашли два бага, исправлены с тестами:
  подтверждение у gate снова уходило в `awaiting_confirmation` (трекер брал сессию
  запустившего; теперь — подтвердившего, колонки `confirmed_by`/`confirm_session_hash`);
  run, который GitHub ещё секунду держит в `waiting` после нашего одобрения, отклонялся как
  «токен не может одобрять» и отменялся. После исправления — 3 passed.
