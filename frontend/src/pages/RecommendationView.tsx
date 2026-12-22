import { useState, useEffect } from 'react'
import { Link, useParams, useNavigate } from 'react-router-dom'
import {
  getAnalysis, getCapabilities, getDecision, getExecution, recordDecision, execute, initializeSandbox, requestAgentTask,
} from '../api'
import { AgentArtifacts } from '../components/AgentArtifacts'
import { ExecutionStatus } from '../components/ExecutionStatus'
import { LevelWarning } from '../components/LevelWarning'
import type { Capability, Decision, Analysis, Execution } from '../types'
import { useSession } from '../hooks/useSession'
import { useUiContext } from '../hooks/useUiContext'

const CONFIDENCE = { high: 'высокая', medium: 'средняя', low: 'низкая' } as const

export function RecommendationView() {
  const { recommendation_id } = useParams<{ recommendation_id: string }>()
  const navigate = useNavigate()
  const { session } = useSession()
  const uiContext = useUiContext()
  const id = Number(recommendation_id)

  const [analysis, setAnalysis] = useState<Analysis | null>(null)
  const [decision, setDecision] = useState<Decision | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<{ text: string; kind: 'success' | 'error' } | null>(null)

  const [acknowledged, setAcknowledged] = useState(false)
  const [baselineAck, setBaselineAck] = useState(false)
  const [executionAck, setExecutionAck] = useState(false)
  const [workflowRiskAck, setWorkflowRiskAck] = useState(false)
  const [executionMode, setExecutionMode] = useState<'local' | 'github_workflow'>('local')
  const [execLoading, setExecLoading] = useState(false)
  const [execution, setExecution] = useState<Execution | null>(null)

  const [capabilities, setCapabilities] = useState<Capability[]>([])

  const approvalId = decision?.id ?? null

  // Уровень мог измениться на другой вкладке или после операции: перечитываем при
  // возврате на вкладку. Это только подсказка, решает всегда сервер.
  useEffect(() => {
    if (!session) return
    let mounted = true
    const refresh = () => {
      getCapabilities()
        .then((result) => { if (mounted) setCapabilities(result.capabilities) })
        .catch(() => { /* без подсказки страница остаётся рабочей */ })
    }
    refresh()
    window.addEventListener('focus', refresh)
    return () => { mounted = false; window.removeEventListener('focus', refresh) }
  }, [session, execution?.state])

  useEffect(() => {
    let mounted = true
    Promise.all([
      getAnalysis(id).then((a) => { if (mounted) setAnalysis(a) }),
      getDecision(id).then(async (d) => {
        if (mounted) setDecision(d)
        // Операция могла быть запущена раньше (или ждёт подтверждения после выхода из системы).
        if (d?.execution_id) {
          const existing = await getExecution(d.execution_id).catch(() => null)
          if (mounted && existing) setExecution(existing)
        }
      }),
    ])
      .catch((err: any) => {
        if (mounted) setLoadError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
      })
      .finally(() => { if (mounted) setLoading(false) })
    return () => { mounted = false }
  }, [id])

  const handleDecision = async (decisionValue: 'approved' | 'rejected') => {
    if (!analysis) return
    const snap = analysis.snapshot
    const subjectAction = analysis.recommendation.subject_action
    setError(null)
    setMessage(null)
    try {
      const result = await recordDecision(id, {
        decision: decisionValue,
        action: subjectAction,
        commit_sha: snap.commit_sha,
        environment: snap.environment,
        snapshot_fingerprint: snap.fingerprint,
        acknowledged: true,
      })
      setDecision(result)
      setAcknowledged(false)
      setMessage({ text: `Решение записано: ${result.decision}`, kind: 'success' })
      setTimeout(() => setMessage(null), 4000)
    } catch (err: any) {
      setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
    }
  }

  const handleBaseline = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!analysis) return
    const snap = analysis.snapshot
    setError(null)
    try {
      const result = await initializeSandbox({
        recommendation_id: analysis.recommendation_id,
        commit_sha: snap.commit_sha,
        environment: snap.environment,
        snapshot_fingerprint: snap.fingerprint,
        acknowledged: true,
      })
      setBaselineAck(false)
      setMessage({ text: `Начальная точка сохранена. SHA: ${result.deployed_sha}`, kind: 'success' })
      setTimeout(() => setMessage(null), 4000)
    } catch (err: any) {
      setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
    }
  }

  const handleExecute = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!approvalId || !analysis) return
    setError(null)
    setExecLoading(true)
    try {
      const result = await execute({
        approval_id: approvalId,
        mode: executionMode,
        ...(executionMode === 'github_workflow' ? { workflow_ref_risk_acknowledged: true } : {}),
      })
      setExecutionAck(false)
      // Результат операции остаётся на странице: blocked/incident/unverifiable — не успех.
      setExecution(result)
      const refreshed = await getDecision(id).catch(() => null)
      if (refreshed) setDecision(refreshed)
    } catch (err: any) {
      setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
      const refreshed = await getDecision(id).catch(() => null)
      if (refreshed) setDecision(refreshed)
    } finally {
      setExecLoading(false)
    }
  }

  if (loading) {
    return (
      <div className="card">
        <h2>Загрузка рекомендации…</h2>
      </div>
    )
  }
  if (loadError || !analysis) {
    return (
      <div className="card">
        <h2>Ошибка</h2>
        <p>{loadError || 'Рекомендация не найдена'}</p>
        <p><button className="btn btn-outline" onClick={() => navigate('/')}>На главную</button></p>
      </div>
    )
  }

  const snap = analysis.snapshot
  const rec = analysis.recommendation
  const decided = decision != null
  const canExecute = decided && decision.decision === 'approved' && !decision.consumed && !!session
  const isDelay = rec.action === 'delay'
  const capability = capabilities.find((item) => item.action === (rec.subject_action ?? 'deploy'))
  const workflowModeAvailable = (uiContext?.workflow_dispatch_enabled ?? false) && rec.subject_action !== 'rollback'

  return (
    <div>
      <nav style={{ marginBottom: '1rem', display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
        <Link to="/">На главную</Link>
      </nav>

      {message && <div className={`message ${message.kind}`}>{message.text}</div>}
      {error && <div className="message error">{error}</div>}

      <section className="card">
        <h2>Рекомендация №{analysis.recommendation_id}</h2>
        <div style={{ display: 'flex', gap: '1rem', flexWrap: 'wrap', alignItems: 'baseline', marginBottom: '0.5rem' }}>
          <span className="badge badge-other">Репозиторий: {snap.repository}</span>
          <span className="badge badge-other">Окружение: {snap.environment}</span>
          <span className="badge badge-other">Коммит: <code style={{ background: 'transparent', padding: 0 }}>{snap.commit_sha}</code></span>
          <span className="badge badge-other">Действие: {rec.subject_action}</span>
          {analysis.origin === 'agent' && (
            <span className="badge badge-other">создано агентом (задача №{analysis.agent_task_id})</span>
          )}
        </div>
        <p className="help monospace">Отпечаток снимка: {snap.fingerprint}</p>
        <p className="help">Время получения: {snap.observed_at}</p>

        <h3>Факты и источники</h3>
        <ul className="fact-list">
          {rec.facts.map((f, i) => <li key={i}>{f}</li>)}
        </ul>

        <p className="help"><b>Режим:</b> {rec.mode} {rec.llm_status !== 'not_requested' && `(модель: ${rec.llm_status})`}</p>
        {rec.llm_explanation && (
          <div style={{ marginTop: '0.5rem' }}>
            <p className="help">Непроверенное объяснение модели:</p>
            <p style={{ background: 'var(--muted-bg)', padding: '0.75rem', borderRadius: 'var(--radius)' }}>{rec.llm_explanation}</p>
          </div>
        )}

        <h3>Предложение: <span style={{ textTransform: 'uppercase' }}>{rec.action}</span></h3>
        <p><b>Ожидаемый результат:</b> {rec.expected_result}</p>
        <p><b>Неопределённость:</b> {rec.uncertainty}</p>
        {rec.confidence && (
          <p>
            <b>Уверенность:</b>{' '}
            <span className="badge badge-other">{CONFIDENCE[rec.confidence]}</span>{' '}
            {rec.confidence_reason}
          </p>
        )}
        <p><b>Риски:</b> {rec.risks}</p>
        <p><b>Откат:</b> {rec.rollback}</p>
        <p><b>Альтернатива:</b> {rec.alternative}</p>
        {(rec.alternatives_considered ?? []).length > 0 && (
          <>
            <p><b>Рассмотренные варианты и почему не они:</b></p>
            <ul className="fact-list">
              {rec.alternatives_considered!.map((item) => (
                <li key={item.option}>{item.option}: {item.rejected_because}</li>
              ))}
            </ul>
          </>
        )}
        <p className="help">Рекомендация не является разрешением на действие.</p>
        {rec.subject_action === 'rollback' && (
          <p className="help">Цель отката должна совпадать с непосредственно предыдущим проверенным локальным состоянием.</p>
        )}
        <p className="help">Неатомарность: GitHub может измениться между проверкой и действием.</p>
      </section>

      <AgentArtifacts artifacts={analysis.agent_artifacts ?? []} />
      {isDelay && session && (analysis.agent_artifacts ?? []).every((item) => item.kind !== 'diagnosis') && (
        <p>
          <button className="btn btn-outline" onClick={async () => {
            try {
              const task = await requestAgentTask({ goal: 'diagnose', recommendation_id: id })
              setMessage({ text: `Агент поставил задачу разбора №${task.id}; результат появится после обновления страницы.`, kind: 'success' })
            } catch (err: any) {
              setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
            }
          }}>Попросить агента разобрать падение</button>
        </p>
      )}

      <section className="card">
        <h2>Решение</h2>
        {session && !isDelay && <LevelWarning capability={capability} decision={decision} />}
        {decided && (
          <div style={{ display: 'flex', gap: '0.5rem', alignItems: 'baseline', marginBottom: '0.5rem' }}>
            <span className={`badge ${decision.decision === 'approved' ? 'badge-success' : 'badge-blocked'}`}>
              {decision.decision}
            </span>
            <span className="help">оператор: {decision.operator ?? decision.operator_name}</span>
            {decision.consumed && <span className="badge badge-blocked">использовано</span>}
          </div>
        )}

        <form onSubmit={(e) => { e.preventDefault(); handleDecision('approved') }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
            <input
              type="checkbox"
              checked={acknowledged}
              onChange={(e) => setAcknowledged(e.target.checked)}
              required
            />
            Я изучил факты, риски, откат и контекст.
          </label>
          <div className="btn-group" style={{ marginTop: '0.5rem' }}>
            <button
              className="btn btn-primary"
              type="submit"
              disabled={!acknowledged || decided || isDelay || !session}
            >
              Одобрить
            </button>
            <button
              className="btn btn-outline"
              type="button"
              onClick={() => handleDecision('rejected')}
              disabled={decided || !session}
            >
              Отклонить
            </button>
          </div>
          <p className="help">
            Адаптивная задержка не может быть одобрена к выполнению. Создание отклонения не
            одобряет и не выполняет действие.
          </p>
        </form>

        {decided && decision.decision === 'approved' && !decision.consumed && (
          <p className="help">
            Одобрение одноразовое. Свежие данные CI повторно проверяются до и после изменения.
          </p>
        )}
      </section>

      {rec.action === 'deploy' && rec.subject_action !== 'rollback' && (
        <section className="card">
          <h2>Начальное состояние симулятора</h2>
          <p className="help">
            Подтвердите этот SHA как начальное состояние учебного симулятора. Это не подтверждает
            реальное развёртывание.
          </p>
          <form onSubmit={handleBaseline}>
            <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
              <input
                type="checkbox"
                checked={baselineAck}
                onChange={(e) => setBaselineAck(e.target.checked)}
                required
              />
              Подтверждаю начальный SHA и снимок CI.
            </label>
            <button
              className="btn btn-outline"
              type="submit"
              disabled={!baselineAck || !session}
            >
              Установить начальное состояние
            </button>
          </form>
        </section>
      )}

      {canExecute && (
        <section className="card">
          <h2>Выполнение</h2>
          <p className="help">
            Выполнить отдельно одобренное действие только в локальном симуляторе. Одобрение
            одноразовое.
          </p>
          {execution && <ExecutionStatus execution={execution} onChange={setExecution} />}
          <form onSubmit={handleExecute}>
            <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
              <input
                type="checkbox"
                checked={executionAck}
                onChange={(e) => setExecutionAck(e.target.checked)}
                required
              />
              Выполнить одобренное действие только в локальном симуляторе.
            </label>

            {workflowModeAvailable && (
              <label style={{ marginTop: '0.75rem', display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                <span style={{ fontWeight: 600, fontSize: '0.9rem' }}>Режим</span>
                <select
                  name="mode"
                  value={executionMode}
                  onChange={(e) => setExecutionMode(e.target.value as 'local' | 'github_workflow')}
                  disabled={execLoading}
                >
                  <option value="local">Без запуска workflow</option>
                  <option value="github_workflow">С учебным GitHub workflow</option>
                </select>
              </label>
            )}

            {workflowModeAvailable && executionMode === 'github_workflow' && (
              <div style={{ marginTop: '0.5rem' }}>
                <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
                  <input
                    type="checkbox"
                    id="workflow-risk"
                    checked={workflowRiskAck}
                    onChange={(e) => setWorkflowRiskAck(e.target.checked)}
                  />
                  Понимаю: run выполняется в учебном репозитории GitHub; gatekeeper одобрит его у окружения
                  training только после сверки с этой операцией, иначе отклонит.
                </label>
              </div>
            )}

            <div className="btn-group" style={{ marginTop: '0.75rem' }}>
              <button
                className="btn btn-primary"
                type="submit"
                disabled={
                  !executionAck ||
                  (executionMode === 'github_workflow' && !workflowRiskAck) ||
                  execLoading ||
                  !session
                }
              >
                {execLoading ? 'Выполняется…' : 'Выполнить'}
              </button>
            </div>
            <p className="help">
                blocked, incident и unverifiable не означают успех. Результат и события доступны в
              журнале.
            </p>
          </form>
        </section>
      )}
      {!canExecute && execution && (
        <section className="card">
          <h2>Результат выполнения</h2>
          <ExecutionStatus execution={execution} onChange={setExecution} />
          <p className="help">
            blocked, incident и unverifiable не означают успех. Подробности — в журнале.
          </p>
        </section>
      )}
    </div>
  )
}
