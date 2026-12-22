# Контракт с GitHub: фича 006

Все вызовы — REST API, `X-GitHub-Api-Version` как в клиенте, без редиректов.

| Метод клиента | HTTP | Ожидание |
|---|---|---|
| `pending_deployments(run_id)` | `GET /actions/runs/{id}/pending_deployments` | список; у элемента `environment.{id,name}`, `current_user_can_approve` |
| `review_pending_deployment(run_id, environment_id, approve, comment)` | `POST` тот же путь, `{environment_ids:[id], state, comment}` | 200; сбой → `GitHubUnavailable` |
| `workflow_run_approvals(run_id)` | `GET /actions/runs/{id}/approvals` | список; `state`, `comment`, `environments[].name` |
| `cancel_workflow_run(run_id)` | `POST /actions/runs/{id}/cancel` | 202; сбой → `GitHubUnavailable` (best effort) |

Run (`GET /actions/runs/{id}`) дополнительно сверяется по `head_branch` = тег `GK_WORKFLOW_REF`.
Статус `waiting` означает паузу у окружения.

Права fine-grained токена: к прежним добавляется Deployments — чтение и запись. Аккаунт
токена должен быть обязательным ревьюером окружения `training`.
