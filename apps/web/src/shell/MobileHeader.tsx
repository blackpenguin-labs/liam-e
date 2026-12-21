import { useRestartConversation } from '../chat/session'
import { createContext, type Ref } from 'react'
import { IconButton } from '../ds'
import { useI18n } from '../i18n/I18n'
export const MobileModelSlot = createContext<HTMLSpanElement | null>(null)

// A detail view passes `onBack`: „Zurück“ then takes the menu button's place (DESIGN.md §7.3).
// „Neue Unterhaltung“ shows in the chat only (`chat`); elsewhere a plus would read as „add one here“.
export function MobileHeader({ title, chat = false, conversationId, onMenu, onBack, modelSlotRef }: { title: string; chat?: boolean; conversationId?: string;onMenu: () => void; onBack?: () => void; modelSlotRef?: Ref<HTMLSpanElement> }) {
  const { texts } = useI18n()
  const restart = useRestartConversation(conversationId)
  return <>{onBack ? <IconButton label={texts.settingsNav.back} icon="arrow-left" onClick={onBack} /> : <IconButton label={texts.shell.openMenu} icon="menu" onClick={onMenu} />}<span className="le-crumb le-crumb--center le-grow">{title}</span>{modelSlotRef && <span className="le-mobile-model" ref={modelSlotRef} />}{chat ? <IconButton label={texts.shell.newConversation} icon="plus" onClick={restart} /> : <span className="le-mobile-header-spacer" aria-hidden="true" />}</>
}
