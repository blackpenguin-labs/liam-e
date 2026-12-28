import { expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import postcss, { type Rule } from 'postcss'

const rules = (file: string) => {
  const found: Rule[] = []
  postcss.parse(readFileSync(join(import.meta.dir, '..', file), 'utf8')).walkRules(rule => { found.push(rule) })
  return found
}
const declarations = (file: string, selector: string) => Object.fromEntries(rules(file)
  .filter(rule => rule.parent?.type === 'root' && rule.selectors.includes(selector))
  .flatMap(rule => rule.nodes.flatMap(node => node.type === 'decl' ? [[node.prop, node.value]] : [])))

test('the settings scroll area spans the sheet, so its scrollbar sits at the edge', () => {
  const base = declarations('prompts/prompts.css', '.le-settings')
  const split = declarations('settings/settings.css', '.le-settings.le-settings--split')
  expect(base['max-width']).toBeUndefined()
  expect(split['max-width']).toBeUndefined()
  expect(split['justify-content']).toBe('center')
})

// Two one-class selectors tie, and then the order in which the lazy stylesheets load decides.
test('the split layout outranks the base settings rule whatever loads first', () => {
  for (const file of ['prompts/prompts.css', 'settings/settings.css']) {
    expect(rules(file).flatMap(rule => rule.selectors)).not.toContain('.le-settings--split')
  }
})

// Without a position, an absolutely placed child such as `.le-sr` escapes the scroll area and makes
// the whole document scrollable: a second scrollbar, with the app sliding out of view.
test.each([
  ['prompts/prompts.css', '.le-settings'],
  ['styles/ds-app.css', '.le-side .le-shell-conversations'],
  ['styles/ds-app.css', '.le-accounts-scroll'],
  ['styles/ds-app.css', '.le-chat-messages'],
  ['styles/ds-app.css', '.le-inbox-scroll'],
  ['styles/ds-app.css', '.le-inbox-reading'],
  ['styles/ds-app.css', '.le-mail-scroll'],
  ['tasks/tasks.css', '.le-tasks'],
  ['calendar/calendar.css', '.le-calendar-agenda'],
  ['calendar/calendar.css', '.le-calendar-grid-page'],
  ['calendar/calendar.css', '.le-time-scroll'],
  ['calendar/calendar.css', '.le-month-grid'],
])('%s: the scroll area %s contains its positioned children', (file, selector) => {
  expect(declarations(file, selector).position).toBe('relative')
})
