import { useSyncExternalStore } from 'react'

const subscribe = () => () => {}

/**
 * False on the server and while React hydrates this component, true afterwards.
 *
 * A lazily loaded route hydrates after the app shell, so a query the shell already started (the UI
 * settings in `AppLocale`) can hold data by then that the server never had. A view that branches on
 * such cached data renders what the server rendered until this turns true, then re-renders.
 */
export function useHydrated() {
  return useSyncExternalStore(subscribe, () => true, () => false)
}
