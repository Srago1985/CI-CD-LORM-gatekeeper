import { Link, Outlet } from 'react-router-dom'
import { useSession } from '../hooks/useSession'
import { useUiContext } from '../hooks/useUiContext'

interface LayoutProps {
  children?: React.ReactNode
}

export function Layout({ children }: LayoutProps) {
  const { session, doLogout: logout, loading } = useSession()
  const uiContext = useUiContext()

  if (loading) {
    return (
      <div className="app">
        <div className="main">
          <div style={{ padding: '2rem', textAlign: 'center', color: 'var(--muted)' }}>
            Загрузка…
          </div>
        </div>
      </div>
    )
  }

  const isAuthenticated = !!session

  return (
    <div className="app">
      <header className="header">
        <div style={{ display: 'flex', alignItems: 'center', gap: '1rem', flexWrap: 'wrap' }}>
          <Link className="brand" to="/">
            Учебный Release Gatekeeper
          </Link>
          <span className="scope">
            Репозиторий: <span id="repo">{uiContext?.repository ?? '—'}</span>
            {' · '}Окружение: <span id="env">{uiContext?.environment ?? '—'}</span>
          </span>
        </div>
        <nav className="nav">
          {!isAuthenticated && <Link to="/">Главная</Link>}
          {isAuthenticated && (
            <>
              <Link to="/capabilities/view">Уровни</Link>
              <Link to="/audit/view">Журнал</Link>
              <Link to="/agent/view">Агент</Link>
              {uiContext?.demo && <Link to="/demo/view">Внешний мир (имитация)</Link>}
            </>
          )}
        </nav>
        <div className="session">
          {isAuthenticated ? (
            <>
              <b>{session.name}</b>
              <button className="btn-logout" onClick={logout}>
                Выйти
              </button>
            </>
          ) : (
            <span style={{ color: 'var(--muted)' }}>Не вошли</span>
          )}
        </div>
      </header>

      {uiContext?.demo && (
        <div className="demo-banner" role="status">
          Демо-режим: GitHub имитируется, действия меняют только учебный симулятор. Сбои внешнего мира
          вызываются на странице «Внешний мир (имитация)».
        </div>
      )}

      <div id="toast-container" />

      <main className="main">
        {children || <Outlet />}
      </main>
    </div>
  )
}
