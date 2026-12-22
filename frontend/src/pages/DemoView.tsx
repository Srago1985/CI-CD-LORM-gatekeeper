import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  completeDemoRun, createAnalysis, getDemoState, rerunDemoCi, setDemoGithub, setDemoWorkflow,
} from '../api'
import { useSession } from '../hooks/useSession'
import { useUiContext } from '../hooks/useUiContext'
import type { DemoCommit, DemoOutcome, DemoRunOutcome, DemoState, DemoTamper } from '../types'

// Feature 005: control panel of the simulated outside world (demo mode only).
const POLL_MS = 2000

const OUTCOME_LABELS: Record<DemoOutcome, string> = {
  success: 'успех',
  failure: 'провал',
  bad_artifact: 'подменённый артефакт',
}

const RUN_OUTCOME_LABELS: Record<DemoRunOutcome, string> = {
  ...OUTCOME_LABELS,
  rejected: 'отклонён gatekeeper, job не выполнялся',
  cancelled: 'отменён gatekeeper, job не выполнялся',
}

// Feature 006: the next run can be tampered with to show the environment gate.
const TAMPER_LABELS: Record<DemoTamper, string> = {
  none: 'без подмены',
  workflow_sha: 'чужой SHA workflow',
  ref: 'другой тег',
}

const RUN_STATUS_LABELS: Record<string, string> = {
  queued: 'в очереди',
  waiting: 'на паузе у окружения training',
  in_progress: 'выполняется',
  completed: 'завершён',
}

function ciBadge(commit: DemoCommit) {
  if (commit.status === 'in_progress') return <span className="badge badge-incident">выполняется</span>
  if (commit.conclusion === 'success') return <span className="badge badge-success">успех</span>
  return <span className="badge badge-blocked">провал</span>
}

function errorText(err: any): string {
  return err?.detail instanceof Object ? JSON.stringify(err.detail) : String(err?.detail ?? err?.message ?? err)
}

export function DemoView() {
  const { session } = useSession()
  const uiContext = useUiContext()
  const navigate = useNavigate()
  const [state, setState] = useState<DemoState | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  const refresh = useCallback(() => {
    getDemoState().then(setState).catch((err) => setError(errorText(err)))
  }, [])

  useEffect(() => {
    if (!session || !uiContext?.demo) return
    refresh()
    const timer = window.setInterval(refresh, POLL_MS)
    return () => window.clearInterval(timer)
  }, [session, uiContext?.demo, refresh])

  const act = async (action: () => Promise<DemoState>) => {
    setError(null)
    setBusy(true)
    try {
      setState(await action())
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const analyze = async (sha: string, action: 'deploy' | 'rollback') => {
    setError(null)
    setBusy(true)
    try {
      const result = await createAnalysis({ commit_sha: sha, environment: 'training', action })
      navigate(`/recommendations/${result.recommendation_id}/view`)
    } catch (err) {
      setError(errorText(err))
      setBusy(false)
    }
  }

  if (uiContext && !uiContext.demo) {
    return <section className="card"><p>Пульт доступен только в демо-режиме.</p></section>
  }
  if (!session) {
    return <section className="card"><p>Войдите, чтобы управлять имитацией.</p></section>
  }
  if (!state) {
    return <section className="card"><p>Загрузка…</p>{error && <div className="message error">{error}</div>}</section>
  }

  const commitName = (sha: string) => state.commits.find((commit) => commit.sha === sha)?.name ?? sha.slice(0, 7)

  return (
    <>
      <section className="card">
        <h2>Внешний мир (имитация)</h2>
        <p className="help">
          Здесь вы играете роль GitHub: меняете CI коммитов, доступность GitHub и исход учебного workflow.
          Пульт не меняет уровни, одобрения, операции и журнал gatekeeper — gatekeeper только наблюдает эти
          изменения и реагирует на них так же, как на настоящем GitHub.
        </p>
        {error && <div className="message error">{error}</div>}
        <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
          <input
            type="checkbox"
            checked={state.github_available}
            disabled={busy}
            onChange={(e) => act(() => setDemoGithub(e.target.checked))}
          />
          GitHub доступен
          {!state.github_available && <span className="badge badge-blocked">недоступен: gatekeeper «ослеп»</span>}
        </label>
      </section>

      <section className="card">
        <h2>Коммиты и CI</h2>
        <p className="help">
          Каждый перезапуск CI — новая попытка: снимок CI меняется, и одобрение, выданное на старый снимок,
          больше не действует.
        </p>
        <table className="demo-table">
          <thead>
            <tr><th>Коммит</th><th>CI</th><th>Попытка</th><th>Анализ</th><th>Перезапустить CI</th></tr>
          </thead>
          <tbody>
            {state.commits.map((commit) => (
              <tr key={commit.name}>
                <td>
                  <b>{commit.name}</b>
                  <div className="help" style={{ fontFamily: 'monospace' }} title={commit.sha}>{commit.sha.slice(0, 12)}…</div>
                </td>
                <td>{ciBadge(commit)}</td>
                <td>{commit.attempt}</td>
                <td>
                  <div className="btn-group">
                    <button className="btn btn-outline" disabled={busy} onClick={() => analyze(commit.sha, 'deploy')}>Деплой</button>
                    <button className="btn btn-outline" disabled={busy} onClick={() => analyze(commit.sha, 'rollback')}>Откат</button>
                  </div>
                </td>
                <td>
                  <div className="btn-group">
                    <button className="btn btn-outline" disabled={busy} onClick={() => act(() => rerunDemoCi(commit.name, 'success'))}>Успех</button>
                    <button className="btn btn-outline" disabled={busy} onClick={() => act(() => rerunDemoCi(commit.name, 'failure'))}>Провал</button>
                    <button className="btn btn-outline" disabled={busy} onClick={() => act(() => rerunDemoCi(commit.name, 'in_progress'))}>Выполняется</button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      <section className="card">
        <h2>Учебный workflow</h2>
        <div style={{ display: 'flex', gap: '1rem', flexWrap: 'wrap', alignItems: 'center' }}>
          <label>
            Автозавершение run{' '}
            <select
              value={state.auto_complete_seconds}
              disabled={busy}
              onChange={(e) => act(() => setDemoWorkflow(Number(e.target.value), state.default_outcome, state.next_tamper))}
            >
              <option value={0}>выключено (завершать вручную)</option>
              {[5, 10, 30, 60].map((seconds) => (
                <option key={seconds} value={seconds}>через {seconds} с после одобрения</option>
              ))}
            </select>
          </label>
          <label>
            Исход по умолчанию{' '}
            <select
              value={state.default_outcome}
              disabled={busy}
              onChange={(e) => act(() => setDemoWorkflow(state.auto_complete_seconds, e.target.value as DemoOutcome, state.next_tamper))}
            >
              {(Object.keys(OUTCOME_LABELS) as DemoOutcome[]).map((outcome) => (
                <option key={outcome} value={outcome}>{OUTCOME_LABELS[outcome]}</option>
              ))}
            </select>
          </label>
          <label>
            Следующий run{' '}
            <select
              value={state.next_tamper}
              disabled={busy}
              onChange={(e) => act(() => setDemoWorkflow(
                state.auto_complete_seconds, state.default_outcome, e.target.value as DemoTamper,
              ))}
            >
              {(Object.keys(TAMPER_LABELS) as DemoTamper[]).map((tamper) => (
                <option key={tamper} value={tamper}>{TAMPER_LABELS[tamper]}</option>
              ))}
            </select>
          </label>
        </div>
        <p className="help">
          Run ждёт у окружения training, пока gatekeeper не сверит его с операцией и не одобрит. Подменённый run
          gatekeeper отклоняет: job не выполняется, уровень не понижается.
        </p>
        {state.runs.length === 0 ? (
          <p className="help">Запусков пока нет: выполните одобренный деплой в режиме «С учебным GitHub workflow».</p>
        ) : (
          <table className="demo-table" style={{ marginTop: '0.75rem' }}>
            <thead>
              <tr><th>Run</th><th>Операция</th><th>Коммит</th><th>Состояние</th><th>Завершить</th></tr>
            </thead>
            <tbody>
              {state.runs.map((run) => (
                <tr key={run.run_id}>
                  <td>{run.run_id}</td>
                  <td>№{run.operation_id}</td>
                  <td>{commitName(run.commit_sha)}</td>
                  <td>
                    {RUN_STATUS_LABELS[run.status] ?? run.status}
                    {run.outcome ? `: ${RUN_OUTCOME_LABELS[run.outcome]}` : ` (${run.age_seconds} с)`}
                    {run.approved && run.status !== 'completed' ? ' — одобрен gatekeeper' : ''}
                    {run.tamper !== 'none' ? ` — подменён: ${TAMPER_LABELS[run.tamper]}` : ''}
                  </td>
                  <td>
                    {run.status !== 'completed' && !run.approved && (
                      <span className="help">ждёт одобрения gatekeeper</span>
                    )}
                    {run.status !== 'completed' && run.approved && (
                      <div className="btn-group">
                        {(Object.keys(OUTCOME_LABELS) as DemoOutcome[]).map((outcome) => (
                          <button
                            key={outcome}
                            className="btn btn-outline"
                            disabled={busy}
                            onClick={() => act(() => completeDemoRun(run.run_id, outcome))}
                          >
                            {OUTCOME_LABELS[outcome]}
                          </button>
                        ))}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="card">
        <h2>Что происходило во внешнем мире</h2>
        {state.log.length === 0 ? (
          <p className="help">Пока ничего.</p>
        ) : (
          <ul>
            {state.log.map((entry, index) => (
              <li key={index}><span className="help">{entry.at}</span> — {entry.text}</li>
            ))}
          </ul>
        )}
        <p className="help">Последствия для gatekeeper (блокировки, инциденты, понижения) — в «Журнале».</p>
      </section>
    </>
  )
}
