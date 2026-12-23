import { useState, useEffect } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { getCapabilities, promoteCapability, requestAgentTask, resolveExecution } from '../api'
import type { CapabilitiesResponse } from '../api'
import { AgentArtifacts } from '../components/AgentArtifacts'
import { useSession } from '../hooks/useSession'

export function CapabilityView() {
  const { session, error: sessionError } = useSession()
  const navigate = useNavigate()
  const [data, setData] = useState<CapabilitiesResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [message, setMessage] = useState<{ text: string; kind: 'success' | 'error' } | null>(null)

  // Promotion form state
  const [promoAction, setPromoAction] = useState<'deploy' | 'rollback'>('deploy')
  const [promoIds, setPromoIds] = useState('')
  const [promoReason, setPromoReason] = useState('')
  const [confirmations, setConfirmations] = useState<Record<string, boolean>>({})
  const [promoLoading, setPromoLoading] = useState(false)
  const [promoError, setPromoError] = useState<string | null>(null)

  // Resolve form state
  const [resolveId, setResolveId] = useState(0)
  const [resolveReason, setResolveReason] = useState('')
  const [resolveLoading, setResolveLoading] = useState(false)
  const [resolveError, setResolveError] = useState<string | null>(null)

  useEffect(() => {
    let mounted = true
    getCapabilities()
      .then((d) => { if (mounted) setData(d) })
      .catch((err: any) => { if (mounted) setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message)) })
      .finally(() => { if (mounted) setLoading(false) })
    return () => { mounted = false }
  }, [])

  const handlePromotion = async (e: React.FormEvent) => {
    e.preventDefault()
    setPromoError(null)
    setMessage(null)
    if (!session) return
    const ids = promoIds.split(',').map((s) => Number(s.trim())).filter((n) => Number.isFinite(n) && n > 0)
    setPromoLoading(true)
    try {
      const result = await promoteCapability(promoAction, {
        reviewed_ids: ids,
        reason: promoReason,
        confirmations: {
          diagnoses: confirmations.diagnoses === true,
          risks: confirmations.risks === true,
          approval: confirmations.approval === true,
          bounds: confirmations.bounds === true,
          rollback: confirmations.rollback === true,
        },
      })
      setMessage({ text: `Уровень ${result.action} повышен до L${result.current_level}`, kind: 'success' })
      setTimeout(() => setMessage(null), 4000)
      setPromoIds('')
      setPromoReason('')
      setConfirmations({})
      await refresh()
    } catch (err: any) {
      setPromoError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
    } finally {
      setPromoLoading(false)
    }
  }

  const handleResolve = async (e: React.FormEvent) => {
    e.preventDefault()
    setResolveError(null)
    setMessage(null)
    if (!session) return
    const executionId = resolveId
    if (!Number.isFinite(executionId) || executionId <= 0) {
      setResolveError('Введите корректный ID операции')
      return
    }
    setResolveLoading(true)
    try {
      const result = await resolveExecution(executionId, { reason: resolveReason, acknowledged: true })
      setMessage({ text: `Разбор записи №${result.id}: ${result.state}`, kind: 'success' })
      setTimeout(() => setMessage(null), 4000)
      setResolveId(0)
      setResolveReason('')
      await refresh()
    } catch (err: any) {
      setResolveError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message))
    } finally {
      setResolveLoading(false)
    }
  }
  const refresh = async () => {
    const d = await getCapabilities()
    setData(d)
  }

  if (loading) {
    return (
      <div className="card">
        <h2>Загрузка уровней…</h2>
      </div>
    )
  }
  if (error || !data) {
    return (
      <div className="card">
        <h2>Ошибка</h2>
        <p>{error || 'Уровни не найдены'}</p>
        <p><button className="btn btn-outline" onClick={() => navigate('/')}>На главную</button></p>
      </div>
    )
  }

  const thresholdInfo = data.promotion_min_count === null
    ? 'Пороги повышения не настроены.'
    : `Порог истории: ${data.promotion_min_count} рекомендаций за ${data.promotion_min_period_seconds} секунд.`

  return (
    <div>
      <nav style={{ marginBottom: '1rem', display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
        <Link to="/">На главную</Link>
      </nav>

      {sessionError && <div className="message error">{sessionError}</div>}
      {message && <div className={`message ${message.kind}`}>{message.text}</div>}

      <section className="card">
        <h2>Уровни возможностей</h2>
        <p className="help">
          Исполнение изменяет только локальный симулятор.
        </p>
        <ul style={{ listStyle: 'none', padding: 0, margin: '0.5rem 0' }}>
          {data.capabilities.map((cap) => (
            <li key={cap.action} style={{ marginBottom: '0.5rem' }}>
              <span style={{ fontWeight: 600 }}>{cap.action}</span>:
              <span className={`badge ${cap.current_level === 4 ? 'badge-l4' : 'badge-l3'}`}>
                L{cap.current_level}
              </span>
              , версия {cap.version}
              {cap.downgraded_at && `, история для повышения считается с ${cap.downgraded_at}`}
            </li>
          ))}
        </ul>
        <p className="help">{thresholdInfo}</p>
        <p className="help">
          Отсчёт истории начинается заново при понижении, установке начального состояния симулятора и смене
          обязательных проверок или порогов повышения; рекомендации до этого момента не засчитываются.
        </p>
        <p><Link to="/audit/view">Изучить журнал рекомендаций и инцидентов</Link></p>
      </section>

      {data.agent_capabilities && (
        <section className="card">
          <h2>Возможности агента</h2>
          <p className="help">
            {data.agent_capabilities.map((cap) => `${cap.name}: L${cap.current_level}`).join(' · ')}
            {' · '}<Link to="/agent/view">Страница агента</Link>
          </p>
        </section>
      )}

      {(data.unresolved_executions ?? []).length > 0 && (
        <section className="card">
          <h2>Незавершённые операции</h2>
          {data.unresolved_executions!.map((item) => (
            <div key={item.id}>
              <p>Операция №{item.id}: {item.action} <code>{item.commit_sha.slice(0, 12)}</code> — {item.state}</p>
              <AgentArtifacts artifacts={item.agent_artifacts} onChange={refresh}>
                {(artifact) => artifact.kind === 'incident_draft' && (
                  <button className="btn btn-outline" onClick={() => {
                    setResolveId(item.id)
                    setResolveReason(String(artifact.content.suggested_resolution_text ?? '').slice(0, 500))
                  }}>Взять текст в форму разбора</button>
                )}
              </AgentArtifacts>
            </div>
          ))}
        </section>
      )}

      <section className="card">
        <h2>Досье агента для повышения</h2>
        <p className="help">Агент только готовит черновик. Повышение выполняет человек в форме ниже.</p>
        <div className="btn-group">
          {(['deploy', 'rollback'] as const).map((action) => (
            <button key={action} className="btn btn-outline" disabled={!session} onClick={async () => {
              try {
                const task = await requestAgentTask({ goal: 'promotion_dossier', capability: action })
                setMessage({ text: `Агент готовит досье (задача №${task.id}); обновите страницу позже.`, kind: 'success' })
              } catch (err: any) {
                setMessage({ text: err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message), kind: 'error' })
              }
            }}>Подготовить досье: {action}</button>
          ))}
        </div>
        {(['deploy', 'rollback'] as const).map((action) => (
          <AgentArtifacts key={action} artifacts={(data.promotion_dossiers?.[action] ?? []).slice(-1)} onChange={refresh}>
            {(artifact) => (
              <button className="btn btn-outline" onClick={() => {
                setPromoAction(action)
                setPromoIds((artifact.content.candidates ?? []).map((c: any) => c.id).join(', '))
                setPromoReason(String(artifact.content.draft_reason ?? '').slice(0, 500))
              }}>Взять в форму повышения</button>
            )}
          </AgentArtifacts>
        ))}
      </section>

      <section className="card">
        <h2>Человеческое повышение L3 → L4</h2>
        <p className="help">
          Человек отдельно повышает деплой и откат с L3 до L4 по истории рекомендаций с
          письменным обоснованием.
        </p>
        {promoError && <div className="message error">{promoError}</div>}
        <form onSubmit={handlePromotion}>
          <label>
            Возможность{' '}
            <select
              name="action"
              value={promoAction}
              onChange={(e) => setPromoAction(e.target.value as 'deploy' | 'rollback')}
            >
              <option value="deploy">Деплой</option>
              <option value="rollback">Откат</option>
            </select>
          </label>
          <label>
            ID изученных рекомендаций через запятую{' '}
            <input
              name="ids"
              value={promoIds}
              onChange={(e) => setPromoIds(e.target.value)}
              pattern="[0-9]+(,[0-9]+)*"
              required
              placeholder="например: 3, 7"
            />
            <p className="help">Укажите ID рассмотренных рекомендаций из журнала.</p>
          </label>
          <label>
            Обоснование{' '}
            <input
              name="reason"
              value={promoReason}
              onChange={(e) => setPromoReason(e.target.value)}
              maxLength={500}
              required
            />
          </label>
          <fieldset>
            <legend>Подтверждаю проверку</legend>
            {[
              ['diagnoses', 'Диагнозов'],
              ['risks', 'Рисков'],
              ['approval', 'Одобрения каждого действия'],
              ['bounds', 'Границ среды'],
              ['rollback', 'Возможности отката'],
            ].map(([key, label]) => (
              <label key={key} style={{ display: 'block', marginBottom: '0.25rem' }}>
                <input
                  type="checkbox"
                  name={key}
                  checked={confirmations[key] === true}
                  onChange={(e) => setConfirmations({ ...confirmations, [key]: e.target.checked })}
                  required
                />
                {label}
              </label>
            ))}
          </fieldset>
          <button
            className="btn btn-primary"
            type="submit"
            disabled={promoLoading || !session}
          >
            {promoLoading ? 'Повышение…' : 'Повысить уровень'}
          </button>
        </form>
      </section>

      <section className="card">
        <h2>Ручной разбор незавершённой операции</h2>
        <p className="help">
          Неопределённая операция требует ручного разбора; автоматического повтора или отката нет.
        </p>
        {resolveError && <div className="message error">{resolveError}</div>}
        <form onSubmit={handleResolve}>
          <label>
            ID операции{' '}
            <input
              name="id"
              type="number"
              value={resolveId}
              onChange={(e) => setResolveId(Number(e.target.value) || 0)}
              min="1"
              required
            />
          </label>
          <label>
            Результат разбора{' '}
            <input
              name="reason"
              value={resolveReason}
              onChange={(e) => setResolveReason(e.target.value)}
              maxLength={500}
              required
            />
          </label>
          <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
            <input
              type="checkbox"
              name="acknowledged"
              required
            />
            Я проверил состояние; автоматического повтора не будет.
          </label>
          <button
            className="btn btn-primary"
            type="submit"
            disabled={resolveLoading || !session}
          >
            {resolveLoading ? 'Разбор…' : 'Завершить разбор'}
          </button>
        </form>
      </section>

      <p><Link to="/">На главную</Link></p>
    </div>
  )
}
