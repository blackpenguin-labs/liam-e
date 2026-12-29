// i18n-exempt: route paths, icon names and identifiers.
import type { IconName } from '../ds'
import type { Catalogue } from '../i18n/catalogue'

export interface SettingsItem { id: string; to: string; icon: IconName; label: string; description: string; outside?: boolean }
export interface SettingsGroup { id: string; label: string; items: SettingsItem[] }

// The settings areas in their four groups (#215). Add implemented areas only; there are no
// placeholder destinations. `outside` items lead to a page outside the settings.
export function settingsGroups(texts: Catalogue): SettingsGroup[] {
  const n = texts.settingsNav
  const item = (id: keyof typeof n.items, to: string, icon: IconName, outside?: boolean): SettingsItem =>
    ({ id, to, icon, label: n.items[id].label, description: n.items[id].description, outside })
  return [
    { id: 'general', label: n.groups.general, items: [
      item('language', '/settings/language', 'languages'),
      item('controls', '/settings/controls', 'arrow-left-right'),
      item('notifications', '/settings/notifications', 'bell'),
    ] },
    { id: 'data', label: n.groups.data, items: [
      item('accounts', '/accounts', 'at-sign', true),
      item('setup', '/settings/setup', 'list-checks'),
      item('folders', '/settings/folders', 'folder'),
      item('rules', '/settings/rules', 'list-filter'),
      item('calendar', '/settings/calendar', 'calendar'),
      item('tasks', '/settings/tasks', 'list-todo'),
      item('notes', '/settings/notes', 'file-text'),
    ] },
    { id: 'assistant', label: n.groups.assistant, items: [
      item('models', '/settings/models', 'sliders-horizontal'),
      item('audio', '/settings/audio', 'audio-lines'),
      item('prompts', '/settings/prompts', 'file-text'),
      item('skills', '/settings/skills', 'puzzle'),
      item('preferences', '/settings/preferences', 'user-round-cog'),
      item('routines', '/settings/routines', 'clock'),
    ] },
    { id: 'privacy', label: n.groups.privacy, items: [
      item('chat', '/settings/chat', 'message-circle'),
      item('access', '/settings/access', 'shield'),
    ] },
  ]
}

/** Every area inside the settings, in display order. */
export function settingsSections(texts: Catalogue): SettingsItem[] {
  return settingsGroups(texts).flatMap(group => group.items).filter(item => !item.outside)
}

/** The area a settings path belongs to and where „Zurück“ leads: an area back to the list, an editor back to its area. */
export function settingsLocation(path: string, texts: Catalogue): { item: SettingsItem; back: string } | undefined {
  const clean = path.replace(/\/+$/u, '')
  const item = settingsSections(texts).find(section => clean === section.to || clean.startsWith(`${section.to}/`))
  if (!item) return undefined
  return { item, back: clean === item.to ? '/settings' : item.to }
}
