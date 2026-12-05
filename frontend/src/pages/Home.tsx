import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useSession } from '../hooks/useSession'
import { createAnalysis, type AnalysisRequest } from '../api'

export function Home() {
  const { session, doLogin, error } = useSession()
  const navigate = useNavigate()
  const [analysisError, setAnalysisError] = useState<string | null>(null)
  const [analysisLoading, setAnalysisLoading] = useState(false)
  const [sha, setSha] = useState('')
  const [action, setAction] = useState<'deploy' | 'rollback'>('deploy')
  const [localLlm, setLocalLlm] = useState(false)

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault()
    const form = e.currentTarget as HTMLFormElement
    const name = (form.elements.namedItem('name') as HTMLInputElement).value
    const password = (form.elements.namedItem('password') as HTMLInputElement).value
    try {
      await doLogin(name, password)
      form.reset()
    } catch {
      // error already set by hook
    }
  }

  const handleAnalysis = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!sha.match(/^[0-9a-f]{40}$/)) {
      setAnalysisError('Нужен полный SHA из 40 строчных шестнадцатеричных символов')
      return
    }
    setAnalysisError(null)
    setAnalysisLoading(true)
    try {
      const result = await createAnalysis({
        commit_sha: sha,
        environment: 'training',
        action,
        explanation_mode: localLlm ? 'local_llm' : 'deterministic',
      } as AnalysisRequest)
      navigate(`/recommendations/${result.recommendation_id}/view`)
    } catch (err: any) {
      setAnalysisError(
        err.detail instanceof Object ? JSON.stringify(err.detail) : String(err.detail ?? err.message)
      )
    } finally {
      setAnalysisLoading(false)
    }
  }

  return (
    <div>
      {!session && (
        <section>
          <h2>Вход оператора</h2>
          {error && <div className="message error">{error}</div>}
          <form onSubmit={handleLogin}>
            <label>
              Имя <input name="name" autoComplete="username" required />
            </label>
            <label>
              Пароль <input name="password" type="password" autoComplete="current-password" required />
            </label>
            <button className="btn btn-primary" type="submit">
              Войти
            </button>
          </form>
        </section>
      )}

      <section>
        <h2>Анализ CI</h2>
        <p className="help">
          Запрос анализирует коммит через GitHub CI и выдаёт детерминированную рекомендацию.
          Рекомендация не является разрешением на действие.
        </p>

        {session && analysisError && <div className="message error">{analysisError}</div>}

        <form onSubmit={handleAnalysis}>
          <label>
            Полный SHA коммита
            <input
              name="sha"
              value={sha}
              onChange={(e) => setSha(e.target.value)}
              pattern="[0-9a-f]{40}"
              maxLength={40}
              placeholder="a1b2c3d…"
              required
            />
          </label>
          <label>
            Действие
            <select
              name="action"
              value={action}
              onChange={(e) => setAction(e.target.value as 'deploy' | 'rollback')}
            >
              <option value="deploy">Деплой</option>
              <option value="rollback">Откат к выбранному SHA</option>
            </select>
          </label>
          <label style={{ display: 'flex', alignItems: 'center', gap: '0.4rem' }}>
            <input
              name="local_llm"
              type="checkbox"
              checked={localLlm}
              onChange={(e) => setLocalLlm(e.target.checked)}
            />
            Запросить объяснение локальной модели
          </label>
          <button
            className="btn btn-primary"
            type="submit"
            disabled={analysisLoading || !session}
          >
            {analysisLoading ? 'Запрос…' : 'Получить данные GitHub и анализ'}
          </button>
        </form>

        {session && (
          <p className="help">
            Вошли как <b>{session.name}</b>. После анализа вы сможете одобрить рекомендацию и
            выполнить действие в учебном симуляторе.
          </p>
        )}
      </section>

      <p>
        <Link to="/audit/view">Журнал действий</Link>
        {' · '}
        <Link to="/capabilities/view">Уровни возможностей и разбор операций</Link>
      </p>
    </div>
  )
}
