# Implementation Plan: Одобрение запуска workflow через окружение GitHub

**Branch**: `006-workflow-environment-gate` | **Date**: 2026-12-22 | **Spec**: [spec.md](./spec.md)

## Summary

Run учебного workflow встаёт на паузу перед job (окружение `training`). Шаг `running` машины
состояний фичи 004 получает подшаг gate: проверить run, записать одобрение, одобрить в GitHub.
Несовпадение — `blocked` без понижения; выполнение в обход — инцидент.

## Technical Context

Python 3.11, FastAPI, SQLite, httpx; React для пульта демо. Без новых зависимостей и настроек.

## Constitution Check

- I (уровни LORM): требование L4 не меняется; gate — дополнительная проверка, не новая возможность.
- II (явное одобрение): одобрение в GitHub выдаёт детерминированный код только для операции,
  одобренной человеком; актор `agent:*` отвергается.
- III (доказательства): решение gate — по свежим данным GitHub и CI.
- IV (аудит): `workflow_gate_approved` до внешнего действия, `workflow_gate_rejected` с причиной.
- V (понижение): выполнение в обход и неожиданные одобрения понижают; отклонение до выполнения —
  нет (решение пользователя, действие не произошло).

## Design

- `storage.py`: колонка `executions.gate_approved_at`; `approve_workflow_gate` (проверка и запись;
  повторный вызов только перепроверяет), `reject_workflow_gate` (`running` → `blocked`).
- `github_client.py`: `pending_deployments`, `review_pending_deployment`,
  `workflow_run_approvals`, `cancel_workflow_run`; новый доверенный хеш workflow.
- `execution.py`: `_validate_workflow_run` сверяет `head_branch`; `_complete_running` разделяет
  «до gate» (несовпадение → отклонение) и «после gate» (как раньше); `_review_gate`;
  истечение срока до gate → отклонение.
- `demo.py`: пауза, одобрение, отклонение, подмена следующего run; пульт во фронтенде.
- `training-deploy.yml`: `environment: training`; релиз `training-v2` (вне PR, с согласия
  пользователя).

## Project Structure

Изменяются `src/gatekeeper/{storage,github_client,execution,demo}.py`,
`.github/workflows/training-deploy.yml`, фронтенд (пульт демо, тексты), тесты, README, HANDOFF.
