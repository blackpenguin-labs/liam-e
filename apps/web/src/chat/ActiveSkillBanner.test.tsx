// i18n-exempt: synthetic fixtures.
import { afterEach, expect, test } from 'bun:test'
import { cleanup, render, screen } from '@testing-library/react'
import { de } from '../i18n/de'
import { I18nProvider } from '../i18n/I18n'
import { ActiveSkillBanner } from './ActiveSkillBanner'
import { isTurnOnlySkill, type ActiveSkillSelection } from './skill-selection'

afterEach(cleanup)

const selection = (slug: string, origin: ActiveSkillSelection['origin'] = 'builtin'): ActiveSkillSelection => ({
  id: `sk-${slug}`, revision_id: `rev-${slug}`, slug, origin, name: slug, version: 1, description: 'Synthetic', workflow_steps: [],
})

function show(skill: ActiveSkillSelection, persistence: 'turn' | 'until_stopped') {
  render(
    <I18nProvider locale="de">
      <ActiveSkillBanner entry={{ skill, persistence }} skillsLoaded={false} onChangePersistence={() => {}} onRemove={() => {}} />
    </I18nProvider>,
  )
}

test.each(['mail_rules', 'folders_labels', 'inbox_cleanup', 'newsletters', 'replies', 'plan_from_mail'])('%s lasts one turn and does not offer "until stopped"', (slug) => {
  expect(isTurnOnlySkill({ slug, origin: 'builtin' })).toBe(true)
  // Even an entry that carries the sticky duration shows the one-turn state and offers no choice.
  show(selection(slug), 'until_stopped')
  expect(screen.queryByRole('button', { name: de.skills.durationUntilStopped })).toBeNull()
  expect(screen.queryByText(de.skills.durationUntilStopped)).toBeNull()
  expect(screen.queryByRole('button', { name: de.skills.durationMenu })).toBeNull()
  expect(screen.getByText(de.skills.activeDuration)).toBeTruthy()
})

test('existing skills and custom skills with a built-in slug keep the duration choice', () => {
  expect(isTurnOnlySkill({ slug: 'daily_briefing', origin: 'builtin' })).toBe(false)
  expect(isTurnOnlySkill({ slug: 'mail_rules', origin: 'custom' })).toBe(false)
  show(selection('daily_briefing'), 'until_stopped')
  expect(screen.getByRole('button', { name: de.skills.durationUntilStopped })).toBeTruthy()
})
