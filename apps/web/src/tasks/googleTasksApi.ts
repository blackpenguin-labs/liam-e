// i18n-exempt: private query keys and fixed error codes.
import { queryOptions } from '@tanstack/react-query'
import { googleTasksGet, googleTasksLists, googleTasksSnapshot } from '../api/generated/sdk.gen'
import { errorCode, unwrap } from '../api/unwrap'

export const googleExportQueryKey = ['tasks', 'google-export'] as const

export const googleTasksQuery = () => queryOptions({
  queryKey: ['google-tasks', 'connection'],
  queryFn: ({ signal }) => unwrap(googleTasksGet({ signal, throwOnError: true })),
  retry: false,
})

export const googleSnapshotQuery = (bindingId: string | null, revision: number) => queryOptions({
  queryKey: ['google-tasks', 'snapshot', bindingId, revision],
  queryFn: ({ signal }) => unwrap(googleTasksSnapshot({ signal, throwOnError: true })),
  retry: false,
})

export const googleListsQuery = () => queryOptions({
  queryKey: ['google-tasks', 'lists'],
  queryFn: ({ signal }) => unwrap(googleTasksLists({ signal, throwOnError: true })),
  retry: false,
})

export function googleTasksError(error: unknown): 'reconnect' | 'stale' | 'destination' | 'error' {
  const code = errorCode(error)
  if (code === 'google_tasks_destination_changed') return 'destination'
  return code === 'google_tasks_reconnect' ? 'reconnect' : (code === 'google_tasks_stale' || code === 'google_tasks_export_stale') ? 'stale' : 'error'
}
