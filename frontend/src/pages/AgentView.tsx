import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { getAgentState, getAgentTask, listAgentTasks, promoteAgentCapability, setAgentPaused } from '../api'
import type { AgentState, AgentTask } from '../types'

function errorText(err: any): string {
  return err?.detail instanceof Object ? JSON.stringify(err.detail) : String(err?.detail ?? err?.message ?? err)
}

function subjectLink(task: AgentTask) {
  if (task.subject_type === 'recommendation') {
    return <Link to={`/recommendations/${task.subject_ref}/view`}>рекомендация №{task.subject_ref}</Link>
  }
  if (task.subject_type === 'commit') return <code>{task.subject_ref.slice(0, 12)}</code>
  if (task.subject_type === 'execution') return <>операция №{task.subject_ref}</>
  return <>{task.subject_ref}</>
}

export function AgentView() {
  const [state, setState] = useState<AgentState | null>(null)
  const [tasks, setTasks] = useState<AgentTask[]>([])
  const [details, setDetails] = useState<AgentTask | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [reason, setReason] = useState('')

  const refresh = useCallback(async () => {
    try {
      const [agent, list] = await Promise.all([getAgentState(), listAgentTasks()])
      setState(agent)
      setTasks(list.tasks)
    } catch (err) {
      setError(errorText(err))
    }
  }, [])

  useEffect(() => {
    // Первичная загрузка и периодическое обновление: агент работает в фоне.
    const first = setTimeout(refresh, 0)
    const timer = setInterval(refresh, 10_000)
    return () => { clearTimeout(first); clearInterval(timer) }
  }, [refresh])

  const togglePause = async () => {
    if (!state) return
    setBusy(true)
    setError(null)
    try {
      await setAgentPaused(!state.paused)
      await refresh()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }

  const promote = async (name: string) => {
    setError(null)
    try {
      await promoteAgentCapability(name, reason)
      setReason('')
      await refresh()
    } catch (err) {
      setError(errorText(err))
    }
  }

  if (!state) {
    return <div className="card"><h2>Загрузка агента…</h2>{error && <p>{error}</p>}</div>
  }

  return (
    <div>
      {error && <div className="message error">{error}</div>}
      <section className="card">
        <h2>LLM-агент</h2>
        <p>
          Состояние:{' '}
          <span className={`badge ${!state.enabled ? 'badge-other' : state.paused ? 'badge-blocked' : 'badge-l3'}`}>
            {!state.enabled ? 'выключен' : state.paused ? 'на паузе' : 'работает'}
          </span>
          {state.model && <> · модель <code>{state.model}</code></>}
          {state.enabled && <> · опрос раз в {state.poll_seconds} с</>}
        </p>
        <p className="help">
          Агент сам создаёт рекомендации, разбирает упавший CI, готовит черновики разбора и досье.
          Одобрение, исполнение, повышение уровня и разбор операций выполняет только человек.
        </p>
        {!state.enabled && <p className="help">Включается переменной GK_AGENT_ENABLED=true вместе с GK_LLM_MODEL.</p>}
        {state.enabled && (
          <button className="btn btn-primary" disabled={busy} onClick={togglePause}>
            {state.paused ? 'Возобновить агента' : 'Остановить агента'}
          </button>
        )}
      </section>

      <section className="card">
        <h2>Возможности агента</h2>
        <ul style={{ listStyle: 'none', padding: 0 }}>
          {state.capabilities.map((cap) => (
            <li key={cap.name} style={{ marginBottom: '0.5rem' }}>
              <b>{cap.name}</b>: <span className="badge badge-l3">L{cap.current_level}</span> из L{cap.registered_level}
              {cap.consecutive_evidence_failures > 0 && `, непроверенных диагнозов подряд: ${cap.consecutive_evidence_failures}`}
              {cap.downgraded_at && `, понижение: ${cap.downgraded_at}`}
              {cap.current_level < cap.registered_level && (
                <button className="btn btn-outline" style={{ marginLeft: '0.5rem' }}
                  disabled={!reason.trim()} onClick={() => promote(cap.name)}>
                  Повысить на один уровень
                </button>
              )}
            </li>
          ))}
        </ul>
        <label>
          Обоснование повышения возможности агента{' '}
          <input value={reason} onChange={(e) => setReason(e.target.value)} maxLength={500} />
        </label>
      </section>

      <section className="card">
        <h2>Задачи агента</h2>
        {tasks.length === 0 && <p className="help">Задач пока нет.</p>}
        <table className="table">
          <thead>
            <tr><th>№</th><th>Цель</th><th>Предмет</th><th>Состояние</th><th>Шаги</th><th>Итог</th><th /></tr>
          </thead>
          <tbody>
            {tasks.map((task) => (
              <tr key={task.id}>
                <td>{task.id}</td>
                <td>{task.goal}</td>
                <td>{subjectLink(task)}</td>
                <td>{task.state}</td>
                <td>{task.steps_used}/{task.max_steps}</td>
                <td>{task.failure_reason ?? task.summary ?? ''}</td>
                <td>
                  <button className="btn btn-outline" onClick={async () => setDetails(await getAgentTask(task.id))}>Шаги</button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </section>

      {details && (
        <section className="card">
          <h2>Шаги задачи №{details.id}</h2>
          <ol>
            {details.tool_calls?.map((item) => (
              <li key={item.id} style={{ marginBottom: '0.5rem' }}>
                <b>{item.tool}</b> — {item.policy_decision}
                <div className="help monospace">{item.args_json}</div>
                <div className="help">{item.result_summary.slice(0, 400)}</div>
              </li>
            ))}
          </ol>
        </section>
      )}
    </div>
  )
}
