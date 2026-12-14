import { expect, test } from 'bun:test'
import { coversLocale } from './audio-capabilities'

test('a capability without languages covers every language; a listed one only its own', () => {
  expect(coversLocale(undefined, 'de')).toBe(true)
  expect(coversLocale({ locales: null }, 'de')).toBe(true)
  expect(coversLocale({ locales: ['en'] }, 'en')).toBe(true)
  expect(coversLocale({ locales: ['en'] }, 'de')).toBe(false)
})
