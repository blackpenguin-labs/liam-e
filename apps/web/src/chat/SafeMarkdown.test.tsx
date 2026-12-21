import { afterEach, expect, test } from 'bun:test'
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
  const { container } = render(<SafeMarkdown text={'https://example.org www.example.org ftp://example.org [x](javascript:alert(1))'} />)
  const links = Array.from(container.querySelectorAll('a'))
  const hrefs = links.map(link => link.getAttribute('href'))
  expect(hrefs).toContain('https://example.org')
  expect(hrefs).toContain('http://www.example.org')
  expect(hrefs).not.toContain('ftp://example.org')
  const bad = links.find(link => link.textContent === 'x')
  expect(bad).toBeDefined()
  expect(bad?.hasAttribute('href')).toBe(false)
})

test('footnote references and backrefs get no href', () => {
  const { container } = render(<SafeMarkdown text={'Text mit Fußnote.[^1]\n\n[^1]: Die Notiz.'} />)
  const links = Array.from(container.querySelectorAll('a'))
  expect(links.length).toBeGreaterThan(0)
  for (const link of links) expect(link.hasAttribute('href')).toBe(false)
})
