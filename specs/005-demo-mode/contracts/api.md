# API: пульт демо-режима

Маршруты существуют только в приложении, созданном `gatekeeper.demo`. Все требуют
действительной сессии оператора (иначе 401); изменяющие — заголовок `X-CSRF-Token`
(иначе 403). Ответ изменяющих маршрутов — новое состояние мира (как `GET /demo/state`).

## `GET /ui-context` (изменён)

Добавлено поле `demo: boolean` — `true` только в демо.

## `GET /demo/state`

```json
{
  "github_available": true,
  "auto_complete_seconds": 10,
  "default_outcome": "success",
  "commits": [
    {"name": "release-1", "sha": "<40 hex>", "label": "Зелёный CI",
     "status": "completed", "conclusion": "success", "attempt": 1}
  ],
  "runs": [
    {"run_id": 9001, "operation_id": 1, "commit_sha": "<40 hex>",
     "status": "queued", "outcome": null, "age_seconds": 3}
  ],
  "log": [{"at": "2026-12-19T10:00:00Z", "text": "CI release-2 перезапущен: провал"}]
}
```

`status` коммита: `completed` или `in_progress`; `conclusion`: `success`, `failure` или
`null`. `status` run: `queued`, `in_progress`, `completed`; `outcome`: `success`,
`failure`, `bad_artifact` или `null`.

## `POST /demo/commits/{name}/rerun`

Тело: `{"result": "success" | "failure" | "in_progress"}`. Новая попытка CI коммита.
404 — неизвестный коммит.

## `POST /demo/github`

Тело: `{"available": boolean}`.

## `POST /demo/workflow`

Тело: `{"auto_complete_seconds": 0..600, "default_outcome": "success" | "failure" | "bad_artifact"}`.
`0` — автозавершение выключено.

## `POST /demo/runs/{run_id}/complete`

Тело: `{"outcome": "success" | "failure" | "bad_artifact"}`. 404 — неизвестный run,
409 — run уже завершён.
