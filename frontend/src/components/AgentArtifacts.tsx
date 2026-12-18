import { useState } from 'react'
import { Link } from 'react-router-dom'
import { sendArtifactFeedback } from '../api'
import type { AgentArtifact } from '../types'

const KIND_TITLE: Record<AgentArtifact['kind'], string> = {
  diagnosis: 'Диагноз агента',
  incident_draft: 'Черновик разбора инцидента',
  promotion_dossier: 'Досье для повышения',
  rollback_proposal: 'Предложение отката',
}

function errorText(err: any): string {
  return err?.detail instanceof Object ? JSON.stringify(err.detail) : String(err?.detail ?? err?.message ?? err)
}

function Feedback({ artifact, onChange }: { artifact: AgentArtifact; onChange?: () => void }) {
  const [state, setState] = useState(artifact.human_feedback)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  if (state) {
    return <p className="help">Отзыв оператора: {state === 'wrong' ? 'неверно (возможность агента понижена)' : 'верно'}</p>
  }
  const send = async (value: 'confirmed' | 'wrong') => {
    setBusy(true)
    setError(null)
    try {
      await sendArtifactFeedback(artifact.id, value)
      setState(value)
      onChange?.()
    } catch (err) {
      setError(errorText(err))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="btn-group" style={{ marginTop: '0.5rem' }}>
      {error && <div className="message error">{error}</div>}
      <button className="btn btn-outline" disabled={busy} onClick={() => send('confirmed')}>Верно</button>
      <button className="btn btn-outline" disabled={busy} onClick={() => send('wrong')}>Неверно</button>
    </div>
  )
}

function Body({ artifact }: { artifact: AgentArtifact }) {
  const content = artifact.content
  if (artifact.kind === 'diagnosis') {
    return (
      <>
        {(content.failures ?? []).map((failure: any, index: number) => (
          <div key={index} style={{ marginBottom: '0.5rem' }}>
            <p><b>{failure.check}</b> (job {failure.job_id}): <span className="badge badge-other">{failure.category}</span></p>
            <p>{failure.summary}</p>
            {failure.confidence && (
              <p className="help">Уверенность: {failure.confidence} — {failure.confidence_reason}</p>
            )}
            {failure.quotes?.length > 0 && (
              <ul className="fact-list">
                {failure.quotes.map((quote: string, i: number) => <li key={i}><code>{quote}</code></li>)}
              </ul>
            )}
            {failure.removed_quotes?.length > 0 && (
              <p className="help">Удалено цитат, которых нет в логе: {failure.removed_quotes.length}</p>
            )}
            {failure.suggested_next_step && <p className="help">Предложение: {failure.suggested_next_step}</p>}
          </div>
        ))}
        <p className="help">Неопределённость: {content.uncertainty}</p>
      </>
    )
  }
  if (artifact.kind === 'incident_draft') {
    return (
      <>
        <p><b>Вероятная причина:</b> {content.probable_cause}</p>
        {content.timeline?.length > 0 && (
          <ul className="fact-list">
            {content.timeline.map((item: any) => <li key={item.audit_id}>событие №{item.audit_id}: {item.note}</li>)}
          </ul>
        )}
        {content.open_questions?.length > 0 && <p className="help">Открытые вопросы: {content.open_questions.join('; ')}</p>}
        <p className="help">Черновик текста разбора: {content.suggested_resolution_text}</p>
      </>
    )
  }
  if (artifact.kind === 'promotion_dossier') {
    return (
      <>
        <p>Подходящие рекомендации: {(content.candidates ?? []).map((item: any) => `№${item.id} (${item.origin})`).join(', ') || 'нет'}</p>
        {content.rejected_ids?.length > 0 && <p className="help">Отброшены как неподходящие: {content.rejected_ids.join(', ')}</p>}
        {content.concerns?.length > 0 && <p className="help">Замечания: {content.concerns.join('; ')}</p>}
        <p className="help">Черновик обоснования: {content.draft_reason}</p>
      </>
    )
  }
  return (
    <p>
      Предложен откат на <code>{content.target_sha}</code>:{' '}
      <Link to={`/recommendations/${artifact.recommendation_id}/view`}>рекомендация №{artifact.recommendation_id}</Link>
      {' '}({content.recommendation_action}). Одобряет только человек.
    </p>
  )
}

export function AgentArtifacts({ artifacts, onChange, children }: {
  artifacts: AgentArtifact[]
  onChange?: () => void
  children?: (artifact: AgentArtifact) => React.ReactNode
}) {
  if (!artifacts.length) return null
  return (
    <>
      {artifacts.map((artifact) => (
        <div key={artifact.id} className="card" style={{ borderStyle: 'dashed' }}>
          <h3>
            {KIND_TITLE[artifact.kind]}{' '}
            <span className="badge badge-other">создано агентом</span>{' '}
            {artifact.kind === 'diagnosis' && (
              <span className={`badge ${artifact.evidence_verified ? 'badge-l3' : 'badge-blocked'}`}>
                {artifact.evidence_verified ? 'цитаты проверены' : 'не проверено'}
              </span>
            )}
          </h3>
          <Body artifact={artifact} />
          <p className="help">Результат агента не является фактом или разрешением. Задача агента №{artifact.task_id}.</p>
          {children?.(artifact)}
          <Feedback artifact={artifact} onChange={onChange} />
        </div>
      ))}
    </>
  )
}
