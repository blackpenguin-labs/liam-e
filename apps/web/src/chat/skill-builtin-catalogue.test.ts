import { expect, test } from 'bun:test'
import { de } from '../i18n/de'
import { en } from '../i18n/en'
import { skillDescription, skillName, skillStep } from './skill-selection'

const slugs = ['mail_rules', 'folders_labels', 'inbox_cleanup', 'newsletters', 'replies', 'plan_from_mail']
const stepIds: Record<string, string[]> = {
  mail_rules: ['check_existing', 'check_targets', 'propose_rule'],
  folders_labels: ['read_existing', 'propose_destinations', 'assign_mail'],
  inbox_cleanup: ['collect_inbox', 'sort_mail', 'unsubscribe', 'propose_cleanup', 'summary'],
  newsletters: ['find_senders', 'inspect_samples', 'propose_unsubscribe'],
  replies: ['find_waiting', 'read_context', 'draft_reply'],
  plan_from_mail: ['find_deadlines', 'check_existing', 'propose_entries'],
}
const tools = [
  'inbox_overview', 'propose_rule', 'propose_provider_destination', 'propose_provider_destination_rename', 'propose_provider_destination_delete',
  'propose_destination_rename', 'propose_destination_delete', 'search_google_tasks', 'propose_google_task',
]

test('every everyday built-in skill has German and English name, description and step texts', () => {
  for (const texts of [de, en]) {
    for (const slug of slugs) {
      const skill = { slug, origin: 'builtin' as const, name: 'Server', description: 'Server' }
      expect(skillName(skill, texts)).not.toBe('Server')
      expect(skillDescription(skill, texts)).not.toBe('Server')
      for (const id of stepIds[slug]!) {
        expect(skillStep(skill, { id, title: 'Server', description: 'Server' }, texts).title).not.toBe('Server')
      }
    }
  }
})

test('the skill card names every tool the new skills add', () => {
  for (const texts of [de, en]) {
    for (const tool of tools) expect(Object.hasOwn(texts.skillProposal.toolNames, tool)).toBe(true)
  }
})
