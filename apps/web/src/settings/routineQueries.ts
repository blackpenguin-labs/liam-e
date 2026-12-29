// i18n-exempt: API query keys.
import { queryOptions } from '@tanstack/react-query'
import { routinePreview, routinesList } from '../api/generated/sdk.gen'
import type { RoutineOut } from '../api/generated/types.gen'
import { unwrap } from '../api/unwrap'

/** How often the list is read again while a run waits or runs. */
export const RUN_POLL_MS = 3000

/** A run that waits or runs. A routine has at most one, and `last_run` is that run while it exists. */
export const isOpenRun = (run: RoutineOut['last_run'] | undefined): boolean => run?.status === 'queued' || run?.status === 'running'

/**
 * A run that is queued or running ends in the worker, which tells the browser nothing. While any
 * routine shows such a run, the list is read again every few seconds until the run is finished,
 * so „wartet“ turns into the result and its conversation link without a reload. Polling pauses
 * while the tab is hidden; the refetch on focus covers the return.
 *
 * This follows the open run and not merely the newest row: the API answers a routine's open run
 * as its `last_run` whatever was recorded after it, and then the run that ended last
 * (`routine_run.latest_by_routine`). A planned time that is skipped while the owner's own run is
 * under way is a newer row, and it neither stops the polling nor replaces that run's result.
 */
export const runPollInterval = (rows: readonly Pick<RoutineOut, 'last_run'>[] | undefined): number | false =>
  rows?.some(row => isOpenRun(row.last_run)) ? RUN_POLL_MS : false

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
