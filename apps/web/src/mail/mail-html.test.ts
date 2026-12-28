import { expect, spyOn, test } from 'bun:test'
import { buildMailDocument, prepareMailDocument } from './mail-html'

const hostile = `<script>alert(1)</script><p onclick="alert(2)">Hi</p><a href="javascript:alert(1)">bad</a><a href="https://example.test/page">link</a><meta http-equiv="refresh" content="0;url=https://evil.test"><form action="https://evil.test"><input></form><iframe src="https://evil.test"></iframe><style>@import url(https://evil.test/a)</style><p style="background:url(https://evil.test/b)">Hi</p><img src="https://images.example.test/x"><img src="cid:embedded">`

test('mail document blocks active markup and remote fetches until explicitly allowed', () => {
  const blocked = buildMailDocument(hostile, false, 'Image unavailable')
  expect(blocked).not.toContain('onclick')
  expect(blocked).not.toContain('javascript:')
  expect(blocked).not.toContain('evil.test')
  expect(blocked).not.toContain('images.example.test')
  expect(blocked).not.toContain('cid:')
  expect(blocked).toContain("img-src 'none'")
  expect(blocked).toContain("form-action 'none'")
  expect(blocked).toContain("frame-src 'none'")
  expect(blocked).toContain("base-uri 'none'")
  expect(blocked).toContain('target="_blank"')
  expect(blocked).toContain('rel="noopener noreferrer"')
  const allowed = buildMailDocument(hostile, true, 'Image unavailable')
  expect(allowed).toContain('https://images.example.test/x')
  expect(allowed).not.toContain('evil.test')
  expect(allowed).not.toContain('cid:')
})

test('only remote image sources offer image loading', () => {
  expect(prepareMailDocument('<p>Text</p><img src="cid:one">', false, 'Image unavailable').hasRemoteImages).toBe(false)
  expect(prepareMailDocument('<img src="https://example.test/pixel">', false, 'Image unavailable').hasRemoteImages).toBe(true)
})

test('dark appearance adapts light colors and preserves dark surfaces', () => {
  const raw = '<div style="background-color:#ffffff;color:#000000">Light</div><div style="background-color:#111111;color:#ffffff">Dark</div>'
  const dark = prepareMailDocument(raw, false, 'Image unavailable', true).document
  expect(dark).toContain('background-color: rgb(34, 45, 43)')
  expect(dark).toContain('background-color:#111111')
  expect(dark).toContain('color: rgb(232, 239, 236)')
  expect(prepareMailDocument(raw, false, 'Image unavailable').document).toContain('background-color:#ffffff')
})

test('dark media rules keep safe colours, strip remote CSS and do not affect light mode', () => {
  const raw = '<style>@media (prefers-color-scheme: dark) {.panel { background-color:#123456; color:#ffffff; background:url(https://evil.test/a) }}</style><div class="panel">Test</div>'
  const dark = prepareMailDocument(raw, false, 'Image unavailable', true).document
  expect(dark).toContain('background-color: rgb(18, 52, 86); color: rgb(255, 255, 255)')
  expect(dark).not.toContain('evil.test')
  expect(prepareMailDocument(raw, false, 'Image unavailable').document).not.toContain('.panel{')
})

test('dark styles repair low contrast and reject unsupported CSS', () => {
  const raw = '<style>@media (prefers-color-scheme:dark){.panel{background:#777777;color:#777777;background-image:url(https://evil.test/x)}} @import url(https://evil.test/y)</style><div class="panel">Test</div>'
  const result = prepareMailDocument(raw, false, 'Image unavailable', true).document
  expect(result).toContain('background-color: rgb(119, 119, 119); color: rgb(0, 0, 0)')
  expect(result).not.toContain('evil.test')
})

test('separate sender rules use the effective inherited background for contrast', () => {
  const raw = '<style>@media(prefers-color-scheme:dark){.panel{background:#fff}.panel p{color:#000}}</style><div class="panel"><p>Visible</p></div>'
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('background-color: rgb(255, 255, 255)')
  expect(result).toContain('color: rgb(0, 0, 0)')
})

test('more specific sender colour wins independently of declaration order', () => {
  const raw = '<style>@media(prefers-color-scheme:dark){.panel p{color:#000}.other{color:#fff}.panel{background:#fff}}</style><div class="panel"><p class="other">Visible</p></div>'
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('color: rgb(0, 0, 0)')
})

test('sender body rules apply to the message root and descendants', () => {
  const raw = '<style>@media(prefers-color-scheme:dark){body{background:#fff}body p{color:#000}}</style><p>Visible</p>'
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('background-color: rgb(255, 255, 255)')
  expect(result).toContain('color: rgb(0, 0, 0)')
})

test.each(['html body', 'html > body'])('nested root selector %s colours the entire canvas', selector => {
  const raw = `<style>@media(prefers-color-scheme:dark){${selector}{background:#fff;color:#000}}</style><p>Visible</p>`
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('background:#ffffff;color:#e8efec')
  expect(result).toContain('background-color: rgb(255, 255, 255)')
  expect(result).toContain('color: rgb(0, 0, 0)')
})

test('sanitized image nodes are never appended into an element of the app document', () => {
  const calls: boolean[] = []
  const hasImage = (nodes: (Node | string)[]) => nodes.some(node =>
    (node instanceof window.DocumentFragment || node instanceof window.Element) && node.querySelector('img'))
  const appendElement = window.Element.prototype.append
  const appendFragment = window.DocumentFragment.prototype.append
  const elementSpy = spyOn(window.Element.prototype, 'append').mockImplementation(function (this: Element, ...nodes: (Node | string)[]) {
    if (hasImage(nodes)) calls.push(this.ownerDocument === document)
    return appendElement.apply(this, nodes)
  })
  const fragmentSpy = spyOn(window.DocumentFragment.prototype, 'append').mockImplementation(function (this: DocumentFragment, ...nodes: (Node | string)[]) {
    if (hasImage(nodes)) calls.push(this.ownerDocument === document)
    return appendFragment.apply(this, nodes)
  })
  try {
    prepareMailDocument('<img src="https://example.test/image">', true, 'Unavailable', true)
    expect(calls).toEqual([false, false, false])
  } finally { elementSpy.mockRestore(); fragmentSpy.mockRestore() }
})

test.each([
  '/* synthetic comment */ ',
  '@charset "UTF-8"; ',
  '@import url(https://evil.test/css); ',
  '<!-- ',
])('dark media rules survive a safe style prelude: %s', prelude => {
  const suffix = prelude === '<!-- ' ? ' -->' : ''
  const raw = `<style>${prelude}@media(prefers-color-scheme:dark){.panel{background:#123456;color:#fff}}${suffix}</style><div class="panel">Synthetic</div>`
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('background-color: rgb(18, 52, 86)')
  expect(result).not.toContain('evil.test')
})

test('important sender light background is resolved before inline descendant text', () => {
  const raw = '<style>@media(prefers-color-scheme:dark){.panel{background:#fff!important}}</style><div class="panel"><p style="color:#000">Visible</p></div>'
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(result).toContain('background-color: rgb(255, 255, 255)')
  expect(result).toContain('color:#000')
})

test('unterminated and nested CSS cannot cause backtracking or introduce rules', () => {
  const raw = `<style>@media (prefers-color-scheme: dark) { ${'a{} '.repeat(5000)}</style>`
  const start = performance.now()
  const result = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(performance.now() - start).toBeLessThan(1000)
  expect(result).not.toContain('a{}')
  const fake = '<!-- <style>@media (prefers-color-scheme:dark){.bad{color:red}}</style> --><p>Test</p>'
  expect(prepareMailDocument(fake, false, 'Unavailable', true).document).not.toContain('.bad{')
  const attr = '<p title="<style>@media (prefers-color-scheme:dark){.bad{color:red}}</style>">Test</p>'
  expect(prepareMailDocument(attr, false, 'Unavailable', true).document).not.toContain('.bad{color:red !important}')
})

test('links remain legible on a preserved mid-dark background', () => {
  const html = '<div style="background-color:#666666"><a href="https://example.test">Link</a></div>'
  const doc = prepareMailDocument(html, false, 'Unavailable', true).document
  expect(doc).toContain('color: rgb(232, 239, 236)')
})

test('presentational attributes survive as styles so buttons stay visible', () => {
  const raw = '<table bgcolor="#0b6e4f" cellpadding="0" align="center"><tr><td valign="top"><a href="https://example.test" style="color:#ffffff">Track</a></td></tr></table><center><font color="#333333">Text</font></center>'
  const doc = buildMailDocument(raw, false, 'Unavailable')
  expect(doc).toContain('background-color:#0b6e4f')
  expect(doc).toContain('align="center"')
  expect(doc).toContain('valign="top"')
  expect(doc).toContain('cellpadding="0"')
  expect(doc).toContain('<center>')
  expect(doc).toContain('color:#333333')
})

test('bgcolor is adapted in dark appearance like an inline background', () => {
  const doc = prepareMailDocument('<table bgcolor="f2f2f2"><tr><td>Text</td></tr></table>', false, 'Unavailable', true).document
  expect(doc).not.toContain('bgcolor')
  expect(doc).toContain('background-color: rgb(34, 45, 43)')
})

test('hidden preheader text stays hidden', () => {
  const doc = buildMailDocument('<div style="display:none!important;max-height:0;overflow:hidden">Preview</div>', false, 'Unavailable')
  expect(doc).toContain('display:none!important')
  expect(doc).toContain('max-height:0')
  expect(doc).toContain('overflow:hidden')
})

test('quoted font families are kept but remote references and positioning are not', () => {
  const doc = buildMailDocument(`<p style="font-family:'Helvetica Neue',sans-serif;position:fixed;background:url(https://evil.test/a)">Text</p>`, false, 'Unavailable')
  expect(doc).toContain("font-family:'Helvetica Neue',sans-serif")
  expect(doc).not.toContain('position')
  expect(doc).not.toContain('evil.test')
})

test('fixed layout widths become maximum widths and small widths stay', () => {
  const raw = '<table width="600" style="min-width:600px"><tr><td width="120">A</td><td style="width:640px">B</td></tr></table><img width="600" height="300" src="https://example.test/x">'
  const doc = buildMailDocument(raw, false, 'Unavailable')
  expect(doc).not.toContain('width="600" style')
  expect(doc).not.toContain('min-width')
  expect(doc).toContain('width:100%;max-width:600px')
  expect(doc).toContain('width="120"')
  expect(doc).toContain('width:100%;max-width:640px')
})

test('long whitespace in untrusted styles is handled in linear time', () => {
  const gap = ' '.repeat(60_000)
  const raw = `<table style="width:600${gap}x;color:red${gap}!${gap}x" width="600${gap}x"><tr><td>Text</td></tr></table>`
  const start = performance.now()
  buildMailDocument(raw, false, 'Unavailable')
  expect(performance.now() - start).toBeLessThan(1000)
})

test('a percentage width and a tighter cap set by the sender stay', () => {
  const doc = buildMailDocument('<table width="600" style="width:50%;max-width:320px"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(doc).toContain('width:50%;max-width:320px')
  expect(doc).not.toContain('width="600"')
})

test('only long unbroken text may break anywhere', () => {
  const doc = buildMailDocument(`<table><tr><td>https://example.test/${'a'.repeat(60)}</td><td>Short words only</td></tr></table>`, false, 'Unavailable')
  expect(doc).toContain('<td style="overflow-wrap:anywhere">https')
  expect(doc).toContain('<td>Short words only</td>')
})

test('a gradient is reduced to a colour the dark appearance can adapt', () => {
  const raw = '<div style="background:linear-gradient(white,white);color:#000">Text</div>'
  const dark = prepareMailDocument(raw, false, 'Unavailable', true).document
  expect(dark).not.toContain('gradient')
  expect(dark).toContain('background-color: rgb(34, 45, 43)')
  expect(buildMailDocument(raw, false, 'Unavailable')).toContain('background-color:white')
})

test('repeated width declarations ignore invalid fallbacks and respect priority', () => {
  const invalidFallback = buildMailDocument('<table style="width:50%;width:bogus"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(invalidFallback).toContain('style="width:50%"')
  expect(invalidFallback).not.toContain('bogus')

  const wideThenBogus = buildMailDocument('<table style="width:600px;width:bogus"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(wideThenBogus).toContain('width:100%;max-width:600px')
  expect(wideThenBogus).not.toContain('bogus')

  const attrWithBogusStyle = buildMailDocument('<table width="600" style="width:bogus"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(attrWithBogusStyle).toContain('width:100%;max-width:600px')
  expect(attrWithBogusStyle).not.toContain('width="600"')

  const importantPercent = buildMailDocument('<table style="width:50%!important;width:600px"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(importantPercent).toContain('style="width:50%!important"')
  expect(importantPercent).not.toContain('600px')

  const importantWide = buildMailDocument('<table style="width:600px!important;width:50%"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(importantWide).toContain('width:100%;max-width:600px')
  expect(importantWide).not.toContain('50%')

  const capsAndMin = buildMailDocument('<table style="width:600px;max-width:320px!important;max-width:800px;min-width:600px!important;min-width:120px"><tr><td>A</td></tr></table>', false, 'Unavailable')
  expect(capsAndMin).toContain('width:100%')
  expect(capsAndMin).toContain('max-width:320px!important')
  expect(capsAndMin).not.toContain('min-width')
})

test('long references in nowrap cells can wrap while short nowrap labels stay intact', () => {
  const longUrl = `https://example.test/${'a'.repeat(60)}`
  const plainCell = buildMailDocument(`<table><tr><td style="white-space:nowrap">${longUrl}</td><td style="white-space:nowrap">Short label</td></tr></table>`, false, 'Unavailable')
  expect(plainCell).toContain(`<td style="overflow-wrap:anywhere">${longUrl}</td>`)
  expect(plainCell).toContain('<td style="white-space:nowrap">Short label</td>')

  const linkedCell = buildMailDocument(`<table><tr><td style="white-space:nowrap"><a href="${longUrl}">${longUrl}</a></td><td style="white-space:nowrap"><a href="${longUrl}">Track order</a></td></tr></table>`, false, 'Unavailable')
  expect(linkedCell).toContain(`<td><a href="${longUrl}"`)
  expect(linkedCell).toContain(`<td style="white-space:nowrap"><a href="${longUrl}"`)

  const importantNowrap = buildMailDocument(`<table><tr><td style="white-space:nowrap!important">${longUrl}</td></tr></table>`, false, 'Unavailable')
  expect(importantNowrap).not.toContain('white-space')
  expect(importantNowrap).toContain('overflow-wrap:anywhere')

  const preCell = buildMailDocument(`<table><tr><td style="white-space:pre">${longUrl}</td></tr></table>`, false, 'Unavailable')
  expect(preCell).toContain('white-space:pre-wrap')
  expect(preCell).toContain('overflow-wrap:anywhere')

  const nowrapPre = buildMailDocument(`<pre style="white-space:nowrap">${longUrl}</pre>`, false, 'Unavailable')
  expect(nowrapPre).toContain('white-space:pre-wrap')
  expect(nowrapPre).toContain('overflow-wrap:anywhere')
})

test('gradients outside the small colour list keep a visible background and bgcolor fallback', () => {
  const namedGradient = '<table bgcolor="#0b6e4f" style="background:linear-gradient(navy,navy)"><tr><td><a href="https://example.test" style="color:#ffffff">Track</a></td></tr></table>'
  const lightNamed = buildMailDocument(namedGradient, false, 'Unavailable')
  expect(lightNamed).not.toContain('gradient')
  expect(lightNamed).toContain('background-color:navy')
  expect(lightNamed).toContain('color:#ffffff')
  const darkNamed = prepareMailDocument(namedGradient, false, 'Unavailable', true).document
  expect(darkNamed).not.toContain('gradient')
  expect(darkNamed).toContain('background-color: rgb(34, 45, 43)')
  expect(darkNamed).toContain('color:#ffffff')

  const transparentGradient = '<table bgcolor="#0b6e4f" style="background:linear-gradient(transparent,transparent)"><tr><td><a href="https://example.test" style="color:#ffffff">Track</a></td></tr></table>'
  const lightFallback = buildMailDocument(transparentGradient, false, 'Unavailable')
  expect(lightFallback).not.toContain('gradient')
  expect(lightFallback).toContain('background-color:#0b6e4f')
  const darkFallback = prepareMailDocument(transparentGradient, false, 'Unavailable', true).document
  expect(darkFallback).not.toContain('gradient')
  expect(darkFallback).toContain('background-color:#0b6e4f')
  expect(darkFallback).toContain('color:#ffffff')

  const bogusGradient = '<table bgcolor="#0b6e4f" style="background:linear-gradient(bogus,bogus)"><tr><td><a href="https://example.test" style="color:#ffffff">Track</a></td></tr></table>'
  expect(buildMailDocument(bogusGradient, false, 'Unavailable')).toContain('background-color:#0b6e4f')

  const inlineFallback = buildMailDocument('<div style="background:#0b6e4f;background:linear-gradient(transparent,transparent);color:#ffffff">Track</div>', false, 'Unavailable')
  expect(inlineFallback).not.toContain('gradient')
  expect(inlineFallback).toContain('background:#0b6e4f')

  const translucentGradient = '<table bgcolor="#0b6e4f" style="background:linear-gradient(rgba(255,255,255,0.5),rgba(255,255,255,0.5))"><tr><td><a href="https://example.test" style="color:#ffffff">Track</a></td></tr></table>'
  const translucentFallback = buildMailDocument(translucentGradient, false, 'Unavailable')
  expect(translucentFallback).not.toContain('gradient')
  expect(translucentFallback).toContain('background-color:#0b6e4f')
})
