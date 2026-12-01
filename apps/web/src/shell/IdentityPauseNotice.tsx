import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useReducer } from 'react'
import { isIdentityRefusal, useIdentityPausedUntil } from '../api/callerIdentity'
import { Notice } from '../ds'
import { useI18n } from '../i18n/I18n'

// While the API cannot confirm the sign-in (503 `caller_identity_unavailable`, #229), say so once
// for the whole app instead of letting each view fail on its own, and reload what failed when the
// pause ends. Mail actions and other changes are never repeated on their own.
export function IdentityPauseNotice() {
  const { texts } = useI18n()
  const client = useQueryClient()
  const until = useIdentityPausedUntil()
  const [, rerender] = useReducer((n: number) => n + 1, 0)
  useEffect(() => {
    const wait = until - Date.now()
    if (wait <= 0) return
    const timer = setTimeout(() => {
      rerender()
      void client.refetchQueries({ type: 'active', predicate: query => query.state.status === 'error' && isIdentityRefusal(query.state.error) })
    }, wait + 50)
    return () => clearTimeout(timer)
  }, [client, until])
  if (until <= Date.now()) return null
  return <div className="le-identity-pause"><Notice tone="info">{texts.shell.identityPaused}</Notice></div>
}
