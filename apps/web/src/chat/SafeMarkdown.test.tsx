import { afterEach, expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { cleanup, render } from '@testing-library/react'
import { SafeMarkdown } from './SafeMarkdown'
afterEach(cleanup)
test('renders only safe links and no HTML or tracking images', () => {
  const { container } = render(<SafeMarkdown text={'<script>alert(1)</script>\n\n[x](javascript:alert(1)) [safe](https://example.org) [mail](mailto:a@example.org) ![pixel](https://example.org/x)'} />)
  expect(container.querySelector('script')).toBeNull()
  expect(container.querySelector('img')).toBeNull()
  const links = container.querySelectorAll('a')
  expect(links[0]!.hasAttribute('href')).toBe(false)
  expect(links[1]!.getAttribute('target')).toBe('_blank')
  expect(links[1]!.getAttribute('rel')).toBe('noopener noreferrer')
  expect(links[2]!.getAttribute('href')).toBe('mailto:a@example.org')
})

test('does not link Apple Shortcuts URLs in chat', () => {
  const { container } = render(<SafeMarkdown text={'[x](shortcuts://run-shortcut?name=a)'} />)
  expect(container.querySelector('a[href]')).toBeNull()
})

test('renders GFM tables, strikethrough, task lists and autolinks inside the answer wrapper', () => {
  const { container } = render(<SafeMarkdown text={'| Von | Betreff |\n|---|---|\n| Anna | Rechnung |\n\n~~alt~~ und https://example.org\n\n- [ ] Aufgabe\n- [x] Erledigt'} />)
  expect(container.querySelector('.le-answer')).not.toBeNull()
  expect(container.querySelector('.le-answer-table table')).not.toBeNull()
  expect(container.querySelectorAll('th').length).toBe(2)
  expect(container.querySelectorAll('td').length).toBe(2)
  expect(container.querySelector('del')?.textContent).toBe('alt')
  const autolink = container.querySelector('a[href="https://example.org"]')
  expect(autolink).not.toBeNull()
  expect(autolink?.getAttribute('target')).toBe('_blank')
  expect(autolink?.getAttribute('rel')).toBe('noopener noreferrer')
  expect(container.querySelector('ul.contains-task-list')).not.toBeNull()
  const boxes = container.querySelectorAll('input[type="checkbox"]')
  expect(boxes.length).toBe(2)
  expect((boxes[0] as HTMLInputElement).checked).toBe(false)
  expect((boxes[1] as HTMLInputElement).checked).toBe(true)
  expect((boxes[0] as HTMLInputElement).disabled).toBe(true)
  expect((boxes[1] as HTMLInputElement).disabled).toBe(true)
})

test('autolinks and explicit links keep the scheme allowlist', () => {
  // Angle brackets make CommonMark link any absolute URI, whatever its scheme — a bare ftp:// stays
  // text because GFM only autolinks http(s) and www. The allowlist must leave such anchors href-less.
  const { container } = render(<SafeMarkdown text={'https://example.org www.example.org <ftp://example.org> <javascript:alert(1)> [x](javascript:alert(1))'} />)
  const links = Array.from(container.querySelectorAll('a'))
  const hrefs = links.map(link => link.getAttribute('href'))
  expect(hrefs).toContain('https://example.org')
  expect(hrefs).toContain('http://www.example.org')
  for (const uri of ['ftp://example.org', 'javascript:alert(1)']) {
    const bad = links.find(link => link.textContent === uri)
    expect(bad).toBeDefined()
    expect(bad?.hasAttribute('href')).toBe(false)
  }
  const explicit = links.find(link => link.textContent === 'x')
  expect(explicit).toBeDefined()
  expect(explicit?.hasAttribute('href')).toBe(false)
})

test('footnote references and backrefs get no href', () => {
  const { container } = render(<SafeMarkdown text={'Text mit Fußnote.[^1]\n\n[^1]: Die Notiz.'} />)
  const links = Array.from(container.querySelectorAll('a'))
  expect(links.length).toBeGreaterThan(0)
  for (const link of links) expect(link.hasAttribute('href')).toBe(false)
})

test('a mixed list keeps a plain item next to a task item', () => {
  const { container } = render(<SafeMarkdown text={'- Summary\n- [ ] Follow up'} />)
  const items = container.querySelectorAll('li')
  expect(items.length).toBe(2)
  const plain = items[0]!
  const task = items[1]!
  // remark-gfm marks only the task item; the plain item must keep its own list-item rendering.
  expect(plain.classList.contains('task-list-item')).toBe(false)
  expect(plain.querySelector('input[type="checkbox"]')).toBeNull()
  expect(plain.textContent).toBe('Summary')
  expect(task.classList.contains('task-list-item')).toBe(true)
  expect(task.querySelector('input[type="checkbox"]')).not.toBeNull()
})

test('the answer CSS hides markers on the task item, never on a list that contains one', () => {
  const css = readFileSync(new URL('../styles/ds.css', import.meta.url), 'utf8').replace(/\/\*[^]*?\*\//g, '')
  const rules = [...css.matchAll(/([^{}]+)\{([^{}]*)\}/g)].map(match => ({ selector: match[1]!.trim(), body: match[2]! }))
  // remark-gfm puts `contains-task-list` on the whole list as soon as one item is a task; no rule
  // may strip markers or indent based on that class, or plain items in a mixed list lose them.
  for (const rule of rules) {
    if (rule.selector.includes('contains-task-list')) {
      expect(rule.body).not.toContain('list-style')
      expect(rule.body).not.toContain('padding-inline-start')
    }
  }
  const hiders = rules.filter(rule =>
    rule.selector.includes('.task-list-item') && !rule.selector.includes('input') && rule.body.includes('list-style: none'))
  expect(hiders.length).toBeGreaterThan(0)
})
