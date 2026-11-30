// i18n-exempt: synthetic test labels.
import { afterEach, expect, mock, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Switch } from './Switch'

afterEach(cleanup)

test('a switch is named by its label, describes itself and reports its state', () => {
  const change = mock((_next: boolean) => {})
  render(<Switch checked={false} onChange={change} label="Präferenzen verwenden" description="Passende Präferenzen gehen an Mistral." />)
  const control = screen.getByRole('switch', { name: 'Präferenzen verwenden' })
  expect(control.getAttribute('aria-checked')).toBe('false')
  expect(control.getAttribute('aria-describedby')).toBeTruthy()
  expect(document.getElementById(control.getAttribute('aria-describedby')!)?.textContent).toBe('Passende Präferenzen gehen an Mistral.')
  fireEvent.click(control)
  expect(change).toHaveBeenCalledWith(true)
})

test('the label toggles the switch too, and an on switch asks to turn off', () => {
  const change = mock((_next: boolean) => {})
  render(<Switch checked onChange={change} label="Verwenden" />)
  fireEvent.click(screen.getByText('Verwenden'))
  expect(change).toHaveBeenCalledWith(false)
  expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true')
})

test('a disabled switch does not change and keeps its reason readable', () => {
  const change = mock((_next: boolean) => {})
  render(<Switch checked={false} disabled onChange={change} label="Zugriff von außen" hint="Erst nach bestätigter Anmeldung möglich." />)
  const control = screen.getByRole('switch', { name: 'Zugriff von außen' })
  fireEvent.click(control)
  expect(change).not.toHaveBeenCalled()
  expect(document.getElementById(control.getAttribute('aria-describedby')!)?.textContent).toBe('Erst nach bestätigter Anmeldung möglich.')
})

test('the switch shows its state by position as well as colour and grows to 44 px on touch', () => {
  const css = readFileSync(new URL('../styles/ds.css', import.meta.url), 'utf8')
  expect(css).toMatch(/\.le-switch\[aria-checked="true"\] \.le-switch-thumb \{[^}]*transform: translateX/u)
  expect(css).toMatch(/@media \(pointer: coarse\) \{ \.le-switch::after \{ content: ''; position: absolute; inset: -9px -1px; \}/u)
})
