// i18n-exempt: private query keys and fixed error codes.
import { queryOptions } from '@tanstack/react-query'
import { googleTasksGet, googleTasksLists } from '../api/generated/sdk.gen'
import { errorCode, unwrap } from '../api/unwrap'

export const googleTasksQuery = () => queryOptions({
  queryKey: ['google-tasks', 'connection'],
  queryFn: ({ signal }) => unwrap(googleTasksGet({ signal, throwOnError: true })),
  retry: false,
})

export const googleListsQuery = () => queryOptions({
  queryKey: ['google-tasks', 'lists'],
  queryFn: ({ signal }) => unwrap(googleTasksLists({ signal, throwOnError: true })),
  retry: false,
})

export function googleTasksError(error: unknown): 'reconnect' | 'stale' | 'error' {
  const code = errorCode(error)
  return code === 'google_tasks_reconnect' ? 'reconnect' : (code === 'google_tasks_stale' || code === 'google_tasks_export_stale') ? 'stale' : 'error'
}
