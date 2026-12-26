import { expect, test } from 'bun:test'
import { formatTaskDue, formatTaskDueRange, isTimeZone } from './format'

// Fixed local noon keeps the current year independent of the test time zone.
const now = new Date(2026, 5, 15, 12)

test('task ranges show both years when they cross a year boundary', () => {
  expect(formatTaskDueRange('2026-01-22', '2027-01-22', 'de', now)).toEqual(['Do., 22.1.2026', 'Fr., 22.1.2027'])
  expect(formatTaskDueRange('2026-01-22', '2027-01-22', 'en', now)).toEqual(['Thu, 1/22/2026', 'Fri, 1/22/2027'])
  expect(formatTaskDueRange('2026-01-22', '2026-02-22', 'de', now)).toEqual(['Do., 22.1.', 'So., 22.2.'])
  expect(formatTaskDueRange('2026-01-22', '2026-02-22', 'en', now)).toEqual(['Thu, 1/22', 'Sun, 2/22'])
  expect(formatTaskDue('2026-01-22', 'de', now)).toBe('Do., 22.1.')
  expect(formatTaskDueRange('2027-01-22', '2027-02-22', 'en', now)).toEqual(['Fri, 1/22/2027', 'Mon, 2/22/2027'])
})

test('time zones accept IANA names and reject offsets and free text', () => {
  for (const zone of ['Europe/Berlin', 'America/Argentina/Buenos_Aires', 'UTC', 'Etc/GMT+1']) expect(isTimeZone(zone)).toBe(true)
  for (const zone of ['', ' ', '+01:00', 'Invalid/Zone', 'Europe/', '../Berlin']) expect(isTimeZone(zone)).toBe(false)
})

test('time zones validate without Intl.supportedValuesOf', () => {
  const intl = Intl as { supportedValuesOf?: unknown }, original = intl.supportedValuesOf
  intl.supportedValuesOf = undefined
  try {
    expect(isTimeZone('Europe/Berlin')).toBe(true)
    expect(isTimeZone('Invalid/Zone')).toBe(false)
  } finally { intl.supportedValuesOf = original }
})
