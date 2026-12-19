import { useEffect, useState } from 'react'
import { getSession, logout, login } from '../api'
import { SessionContext } from '../hooks/sessionContext'

export function SessionProvider({ children }: { children: React.ReactNode }) {
  const [session, setSessionState] = useState<{ name: string } | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let mounted = true
    getSession()
      .then((result) => {
        if (mounted) setSessionState(result)
      })
      .catch(() => {
        if (mounted) setSessionState(null)
      })
      .finally(() => {
        if (mounted) setLoading(false)
      })
    return () => {
      mounted = false
    }
  }, [])

  const doLogin = async (name: string, password: string) => {
    setError(null)
    try {
      const result = await login(name, password)
      setSessionState(result)
    } catch (err: unknown) {
      const detail = err instanceof Object && 'detail' in err ? (err as { detail?: unknown }).detail : null
      setError(typeof detail === 'string' ? detail : 'Не удалось войти')
      throw err
    }
  }

  const doLogout = async () => {
    try {
      await logout()
    } finally {
      setSessionState(null)
    }
  }

  return (
    <SessionContext.Provider value={{
      session,
      loading,
      setSession: setSessionState,
      doLogin,
      doLogout,
      error,
    }}>
      {children}
    </SessionContext.Provider>
  )
}
