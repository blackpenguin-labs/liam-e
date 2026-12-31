import type { MessageListItemOut } from '../api/generated/types.gen'

type Action = 'archive' | 'trash' | 'spam' | 'mark_read' | 'mark_unread' | 'flag' | 'unflag'

// List items carry the index key. The reader receives only its public category.
export function providerActionAllowedInFolder(mail: Pick<MessageListItemOut, 'folder' | 'provider_actions_read_only'>, action: Action): boolean {
  const folder = mail.folder.toUpperCase()
  if (mail.provider_actions_read_only || folder === 'SENT') return false
  if (action === 'archive') return folder === 'INBOX'
  if (action === 'trash' || action === 'spam') return folder === 'INBOX' || folder === 'ARCHIVE'
  return true
}
