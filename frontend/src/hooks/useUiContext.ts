import { useEffect, useState } from 'react'
import { getUiContext, type UiContext } from '../api'

let cached: UiContext | null = null

export function useUiContext(): UiContext | null {
  const [context, setContext] = useState<UiContext | null>(cached)

  useEffect(() => {
    if (cached) return
    let mounted = true
    getUiContext()
      .then((result) => {
        cached = result
        if (mounted) setContext(result)
      })
      .catch(() => {
        // Контекст — информационный; при недоступности остаются заглушки.
      })
    return () => {
      mounted = false
    }
  }, [])

  return context
}
