import { useState, useEffect } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { listAudit, type AuditEvent } from '../api'

interface SnapshotSummary {
  repository: string
  commit_sha: string
  environment: string
  fingerprint: string
}

interface RecommendationSummary {
  action: string
  risks: string
  facts?: string[]
}

const SUBJECT_LABELS: Record<string, string> = {
  recommendation: 'Рекомендация',
  approval: 'Одобрение',
  execution: 'Исполнение',
  agent_task: 'Задача агента',
  agent_artifact: 'Артефакт агента',
}

function subjectLabel(event: AuditEvent): string {
  const label = event.subject_type ? SUBJECT_LABELS[event.subject_type] : undefined
  return label && event.subject_id !== null ? `${label} #${event.subject_id}` : `Объект: ${event.action_id}`
}

export function AuditView() {
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const [page, setPage] = useState<{ events: AuditEvent[]; next_after_id: number | null }>({ events: [], next_after_id: null })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const afterId = Number(searchParams.get('after_id') || 0)

  useEffect(() => {
    let mounted = true
    listAudit(afterId, 100)
      .then((p) => { if (mounted) setPage(p) })
      .catch((err: any) => { if (mounted) setError(err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message)) })
      .finally(() => { if (mounted) setLoading(false) })
    return () => { mounted = false }
  }, [afterId])

  const severityBadge = (result: string) => {
    switch (result) {
      case 'verified_success': return <span className="badge badge-success">успех</span>
      case 'blocked': return <span className="badge badge-blocked">заблокировано</span>
      case 'incident': return <span className="badge badge-incident">инцидент</span>
      case 'unverifiable': return <span className="badge badge-incident">непроверено</span>
      case 'dispatch_unknown': return <span className="badge badge-incident">неизвестно</span>
      case 'failed': return <span className="badge badge-blocked">ошибка</span>
      case 'reviewed': return <span className="badge badge-other">разобрано</span>
      case 'reserved': return <span className="badge badge-other">зарезервировано</span>
      case 'running': return <span className="badge badge-other">выполняется</span>
      case 'verified': return <span className="badge badge-other">проверено</span>
      case 'dispatching': return <span className="badge badge-other">отправлено</span>
      case 'sandbox_applied': return <span className="badge badge-other">применено</span>
      case 'awaiting_confirmation': return <span className="badge badge-incident">ждёт подтверждения</span>
      case 'approved': return <span className="badge badge-success">одобрено</span>
      default: return <span className="badge badge-other">{result}</span>
    }
  }

  if (loading) {
    return (
      <div className="card">
        <h2>Загрузка журнала…</h2>
      </div>
    )
  }
  if (error) {
    return (
      <div className="card">
        <h2>Ошибка</h2>
        <p>{error}</p>
        <p><button className="btn btn-outline" onClick={() => navigate('/')}>На главную</button></p>
      </div>
    )
  }

  return (
    <div>
      <nav style={{ marginBottom: '1rem', display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
        <Link to="/">На главную</Link>
      </nav>

      <section className="card">
        <h2>Журнал действий</h2>
        <p className="help">
          Транзакционный аудит всех операций gatekeeper. Показано до 100 событий на страницу.
        </p>

        {page.events.length === 0 && (
          <div className="empty">Записей пока нет.</div>
        )}

        <div className="audit-list">
          {page.events.map((event) => {
            const snapshot = (event.snapshot ?? {}) as SnapshotSummary
            const recommendation = (event.recommendation ?? {}) as RecommendationSummary
            return (
              <section key={event.id} className="audit-item">
                <header>
                  <h3>#{event.id} — {event.type}</h3>
                </header>
                <div className="audit-meta">
                  <span>Время: {event.timestamp}</span>
                  <span>Участник: <b>{event.actor}</b></span>
                  <span>Результат: {severityBadge(event.result)}</span>
                  {event.action_id && <span>{subjectLabel(event)}</span>}
                </div>
                {snapshot.repository && (
                  <div style={{ marginTop: '0.35rem', fontSize: '0.85rem', color: 'var(--muted)' }}>
                    Репозиторий: {snapshot.repository} · коммит: <code>{snapshot.commit_sha}</code> · окружение: {snapshot.environment}
                  </div>
                )}
                {recommendation.action && (
                  <>
                    <div style={{ marginTop: '0.35rem' }}>
                      <ul style={{ margin: '0.25rem 0 0.25rem 1.25rem', padding: 0, listStyle: 'none' }}>
                        {(recommendation.facts ?? []).slice(0, 3).map((f: string, i: number) => (
                          <li key={i}>{f}</li>
                        ))}
                      </ul>
                    </div>
                    <p style={{ fontSize: '0.85rem', margin: '0.25rem 0' }}>
                      Рекомендация: <b>{recommendation.action}</b> ·
                      риски: {recommendation.risks}
                    </p>
                  </>
                )}
                <div className="audit-evidence">
                  {event.evidence}
                </div>
              </section>
            )
          })}
        </div>

        {page.next_after_id != null && page.next_after_id > 0 && (
          <div className="pagination">
            <a
              href={`/audit/view?after_id=${page.next_after_id}`}
              className="page-link"
              onClick={(e) => {
                e.preventDefault()
                navigate(`/audit/view?after_id=${page.next_after_id}`)
              }}
            >
              Следующая страница
            </a>
          </div>
        )}
      </section>

      <p><Link to="/">На главную</Link></p>
    </div>
  )
}
