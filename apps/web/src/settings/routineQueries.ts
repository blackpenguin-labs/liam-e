// i18n-exempt: API query keys.
import { queryOptions } from '@tanstack/react-query'
import { routinePreview, routinesList } from '../api/generated/sdk.gen'
import { unwrap } from '../api/unwrap'

export const routinesQuery = () => queryOptions({
  queryKey: ['routines'],
  refetchOnWindowFocus: 'always',
  queryFn: ({ signal }) => unwrap(routinesList({ signal, throwOnError: true })),
})

/** The next planned times of a schedule. Reads and stores nothing; the key is the schedule itself. */
export const routinePreviewQuery = (schedule: { start_local: string; timezone: string; rrule: string }, count = 5) => queryOptions({
  queryKey: ['routines', 'preview', schedule.start_local, schedule.timezone, schedule.rrule, count],
  retry: false,
  queryFn: ({ signal }) => unwrap(routinePreview({ body: { ...schedule, count }, signal, throwOnError: true })),
})
