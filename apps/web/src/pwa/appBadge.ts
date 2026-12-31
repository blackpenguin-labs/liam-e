import { useEffect } from 'react'

export interface BadgeTarget {
  setAppBadge?: (count: number) => Promise<void>
  clearAppBadge?: () => Promise<void>
}

/** Writes the count to the installed app's icon. Browsers without the Badging API, or that refuse
 * it (iOS without notification permission), keep their icon as it is. */
export function writeAppBadge(count: number, target: BadgeTarget = navigator as BadgeTarget): void {
  const written = count > 0 ? target.setAppBadge?.(count) : target.clearAppBadge?.()
  written?.catch(() => {})
}

/** Keeps the icon badge at `count`; an unknown count leaves it untouched. */
export function useAppBadge(count: number | undefined): void {
  useEffect(() => {
    if (count !== undefined) writeAppBadge(count)
  }, [count])
}
