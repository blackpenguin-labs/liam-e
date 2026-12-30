import { useQuery } from '@tanstack/react-query'
import { Notice } from '../ds'
import { useI18n } from '../i18n/I18n'
import { useHydrated } from '../shell/useHydrated'
import { badgeNeedsPermission, pushDeviceQuery } from './pushDevice'

/**
 * Start-page notice in the installed app while the icon cannot show the unread count (#774).
 * Silent where the server has no push keys, because nothing on this device could be turned on.
 */
export function BadgePermissionHint({ onOpen }: { onOpen: () => void }) {
  const { texts } = useI18n()
  const t = texts.pushSettings
  const hydrated = useHydrated()
  const missing = hydrated && badgeNeedsPermission()
  const { data } = useQuery({ ...pushDeviceQuery(), enabled: missing })
  if (!missing || (data?.kind !== 'off' && data?.kind !== 'blocked')) return null
  return <Notice tone="info" live={false} action={{ label: t.badgeHintAction, onClick: onOpen }}>{t.badgeHint}</Notice>
}
