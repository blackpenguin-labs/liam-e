// i18n-exempt: API query keys.
import { queryOptions } from '@tanstack/react-query'
import { routinePreview, routinesList } from '../api/generated/sdk.gen'
import type { RoutineOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'

/** How often the list is read again while a run waits or runs. */
export const RUN_POLL_MS = 3000

/**
 * A run that is queued or running ends in the worker, which tells the browser nothing. While any
 * routine shows such a run, the list is read again every few seconds until the run is finished,
 * so „wartet“ turns into the result and its conversation link without a reload. Polling pauses
 * while the tab is hidden; the refetch on focus covers the return.
 */
export const runPollInterval = (rows: readonly Pick<RoutineOut, 'last_run'>[] | undefined): number | false =>
  rows?.some(row => row.last_run?.status === 'queued' || row.last_run?.status === 'running') ? RUN_POLL_MS : false

const listRoutines = ({ signal }: { signal: AbortSignal }): Promise<RoutineOut[]> => unwrap(routinesList({ signal, throwOnError: true }))

export const routinesQuery = () => queryOptions({
  queryKey: ['routines'],
  refetchOnWindowFocus: 'always',
  refetchInterval: query => runPollInterval(query.state.data as RoutineOut[] | undefined),
  queryFn: listRoutines,
})

/** The next planned times of a schedule. Reads and stores nothing; the key is the schedule itself. */
export const routinePreviewQuery = (schedule: { start_local: string; timezone: string; rrule: string }, count = 5) => queryOptions({
  queryKey: ['routines', 'preview', schedule.start_local, schedule.timezone, schedule.rrule, count],
  retry: false,
  queryFn: ({ signal }) => unwrap(routinePreview({ body: { ...schedule, count }, signal, throwOnError: true })),
})
