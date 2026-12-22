import { useEffect, useState } from 'react'
import { confirmExecution, getExecution } from '../api'
import type { Execution } from '../types'

// Feature 004: these states are advanced in the background; the page polls them.
const TRACKED = new Set(['dispatching', 'running', 'verifying', 'sandbox_applied'])
const POLL_MS = 5000

const STATE_LABELS: Record<string, string> = {
  reserved: 'зарезервирована',
  dispatching: 'отправляется в GitHub',
  running: 'ожидает результат workflow',
  verifying: 'workflow подтверждён, применяется',
  sandbox_applied: 'применена, проверяется',
  awaiting_confirmation: 'ждёт подтверждения оператора',
  verified_success: 'успешно выполнена и проверена',
  blocked: 'заблокирована',
  failed: 'workflow завершился неуспешно',
  unverifiable: 'результат невозможно проверить',
  dispatch_unknown: 'результат запуска неизвестен',
  incident: 'инцидент',
  reviewed: 'разобрана оператором',
}

// Feature 006: the run waits at the training environment until the gatekeeper approves it.
function stateLabel(execution: Execution): string {
  if (execution.state === 'running' && execution.github_run_id !== null) {
    return execution.gate_approved_at
      ? 'gatekeeper одобрил run, ожидает результат workflow'
      : 'run на паузе у окружения training, gatekeeper сверяет его с операцией'
  }
  return STATE_LABELS[execution.state] ?? execution.state
}

function remaining(deadline: number, now: number): string {
  const seconds = Math.max(0, deadline - now)
  const minutes = Math.floor(seconds / 60)
  return `${minutes} мин ${seconds % 60} с`
}

function errorText(err: any): string {
  return err?.detail instanceof Object ? JSON.stringify(err.detail) : String(err?.detail ?? err?.message ?? err)
}

export function ExecutionStatus({ execution, onChange }: {
  execution: Execution
  onChange: (execution: Execution) => void
}) {
  const [now, setNow] = useState(() => Math.floor(Date.now() / 1000))
  const [confirming, setConfirming] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const tracked = TRACKED.has(execution.state)

  useEffect(() => {
    if (!tracked) return
    let mounted = true
    const timer = window.setInterval(() => {
      setNow(Math.floor(Date.now() / 1000))
      getExecution(execution.id)
        .then((fresh) => { if (mounted && fresh) onChange(fresh) })
        .catch(() => { /* временная ошибка: повторим на следующем тике */ })
    }, POLL_MS)
    return () => { mounted = false; window.clearInterval(timer) }
  }, [execution.id, tracked, onChange])

  const handleConfirm = async () => {
    setError(null)
    setConfirming(true)
    try {
      onChange(await confirmExecution(execution.id))
    } catch (err: any) {
      setError(errorText(err))
    } finally {
      setConfirming(false)
    }
  }

  const success = execution.state === 'verified_success'
  return (
    <div className={`message ${success ? 'success' : tracked ? 'info' : execution.state === 'awaiting_confirmation' ? 'warning' : 'error'}`}>
      <div>
        Операция №{execution.id}: <b>{stateLabel(execution)}</b> ({execution.state})
        {execution.outcome ? `; ${execution.outcome}` : ''}
      </div>
      {execution.github_run_id !== null && <div>GitHub run: {execution.github_run_id}</div>}
      {tracked && execution.deadline_at !== null && (
        <div>
          До истечения срока ожидания: {remaining(execution.deadline_at, now)}. Страница обновляется сама;
          закрыть её можно — проверка продолжится на сервере.
        </div>
      )}
      {execution.state === 'awaiting_confirmation' && (
        <div style={{ marginTop: '0.5rem' }}>
          <p className="help">
            Workflow завершился, но сессии оператора, запустившего операцию, уже нет. Уровень не понижен,
            симулятор не изменён. Подтверждение повторит все проверки разрешения и применит результат.
          </p>
          <button className="btn btn-primary" type="button" onClick={handleConfirm} disabled={confirming}>
            {confirming ? 'Подтверждается…' : 'Подтвердить применение'}
          </button>
        </div>
      )}
      {error && <div className="message error" style={{ marginTop: '0.5rem' }}>{error}</div>}
    </div>
  )
}
