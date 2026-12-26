import { expect, mock, test } from 'bun:test'
import createDOMPurify from 'dompurify'
import { prepareMailDocument } from './mail-html'

const originalFactory = createDOMPurify

function returnNullForPass(pass: 'body' | 'stylesheet') {
  let calls = 0
  mock.module('dompurify', () => ({
    default: (window: Parameters<typeof originalFactory>[0]) => {
      const purifier = originalFactory(window)
      const sanitize = purifier.sanitize.bind(purifier)
      purifier.sanitize = ((input: string, options: { ALLOWED_TAGS?: string[] }) => {
        const stylesheet = options.ALLOWED_TAGS?.length === 1 && options.ALLOWED_TAGS[0] === 'style'
        if (stylesheet === (pass === 'stylesheet')) { calls++; return null }
        return sanitize(input, options)
      }) as typeof purifier.sanitize
      return purifier
    },
  }))
  return () => calls
}

test('a null body fragment renders no raw mail', () => {
  const calls = returnNullForPass('body')
  try {
    const raw = '<p onclick="alert(1)">Private body marker</p>'
    const result = prepareMailDocument(raw, false, 'Unavailable')
    expect(calls()).toBe(1)
    expect(new window.DOMParser().parseFromString(result.document, 'text/html').body.innerHTML).toBe('')
    expect(result.document).not.toContain(raw)
  } finally { mock.module('dompurify', () => ({ default: originalFactory })) }
})

test('a null stylesheet fragment leaves sender styles out of the sanitized body', () => {
  const calls = returnNullForPass('stylesheet')
  try {
    const raw = '<style>@media(prefers-color-scheme:dark){.panel{background:#123456}}</style><p class="panel" onclick="alert(1)">Visible</p>'
    const result = prepareMailDocument(raw, false, 'Unavailable', true).document
    expect(calls()).toBe(1)
    expect(result).toContain('Visible')
    expect(result).not.toContain('rgb(18, 52, 86)')
    expect(result).not.toContain('#123456')
    expect(result).not.toContain('onclick')
    expect(result).not.toContain(raw)
  } finally { mock.module('dompurify', () => ({ default: originalFactory })) }
})
