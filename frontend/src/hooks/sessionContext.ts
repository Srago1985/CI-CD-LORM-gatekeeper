import { createContext } from 'react'

export interface SessionContextValue {
  session: { name: string } | null
  loading: boolean
  setSession: (s: { name: string } | null) => void
  doLogin: (name: string, password: string) => Promise<void>
  doLogout: () => Promise<void>
  error: string | null
}

export const SessionContext = createContext<SessionContextValue | null>(null)
