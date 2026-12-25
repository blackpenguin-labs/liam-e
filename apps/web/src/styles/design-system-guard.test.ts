import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'

// DESIGN.md: every colour, size and space comes from tokens.css, every control from `ds/`.
// This guard scans all of `apps/web/src` for the four ways around that: hex colours, literal font
// sizes and spacing, Tailwind size classes, and own controls outside `ds/`.
const root = new URL('..', import.meta.url).pathname

type Kind = 'hex' | 'font-size' | 'spacing' | 'tailwind' | 'control'
type Violation = { kind: Kind; text: string }

/** An allowed exception: one file, optionally narrowed to the offending text, and always a reason. */
type Exception = { kind: Kind; file: string; text?: string; reason: string }
const EXCEPTIONS: Exception[] = [
  { kind: 'hex', file: 'mail/mail-html.ts', reason: 'the mail renderer maps colours of untrusted mail HTML and gives the sandboxed document its own canvas; app tokens do not reach into it' },
  { kind: 'font-size', file: 'mail/mail-html.ts', reason: 'the sandboxed mail document is styled without the app stylesheets' },
  { kind: 'spacing', file: 'mail/mail-html.ts', reason: 'the sandboxed mail document is styled without the app stylesheets' },
  { kind: 'hex', file: 'pwa/service-worker.ts', reason: 'the offline page is a standalone document; no stylesheet or token is available when the network is gone' },
  { kind: 'font-size', file: 'pwa/service-worker.ts', reason: 'the offline page is a standalone document without the stylesheets' },
  { kind: 'spacing', file: 'pwa/service-worker.ts', reason: 'the offline page is a standalone document without the stylesheets' },
  { kind: 'hex', file: 'routes/__root.tsx', text: '#0e6b5e', reason: 'the theme-color meta tag takes a literal colour for the browser chrome; CSS variables do not resolve there' },
  { kind: 'spacing', file: 'styles/ds.css', text: '16px', reason: 'centres a text line on the 16 px icon that follows it; the icon size has no token' },
  { kind: 'tailwind', file: 'not-found.tsx', reason: 'fallback that runs when no screen is contributed and must work without the ds styles' },
  { kind: 'tailwind', file: 'route-error.tsx', reason: 'fallback that runs when no screen is contributed and must work without the ds styles' },
  { kind: 'control', file: 'route-error.tsx', reason: 'fallback that runs when no screen is contributed and must work without the ds components' },
  { kind: 'control', file: 'mail/ActionToast.tsx', reason: 'text actions in the toast notice use the design system link style; the menu trigger needs the element itself to spread its props on' },
  { kind: 'control', file: 'chat/SlashPicker.tsx', reason: 'option row of a listbox; the row holds two lines and a description, which no ds control offers' },
]

function files(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => entry.isDirectory() ? files(join(dir, entry.name)) : [join(dir, entry.name)])
}

/** Whether a file is outside the guard: tests, generated code, the token definitions and anything that is not source. */
function skipped(file: string) {
  return !/\.(css|tsx?)$/u.test(file) || /\.test\.[tj]sx?$/u.test(file) || file.startsWith('api/generated/') || file.startsWith('test/') || file === 'routeTree.gen.ts' || file === 'styles/tokens.css'
}

function stripComments(source: string, file: string) {
  const blocks = source.replace(/\/\*[\s\S]*?\*\//gu, ' ')
  return file.endsWith('.css') ? blocks : blocks.replace(/(^|\s)\/\/.*$/gmu, '$1')
}

const unit = /(-?\d*\.?\d+)(px|rem|em|pt)(?![\w-])/gu
const literal = (value: string) => [...value.matchAll(unit)].filter(([, number]) => Number(number) !== 0).map(([text]) => text)
const hex = /(?<![\w&#])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/giu
const tailwind = /(?<![\w-])(?:[a-z-]+:)*-?(?:text|p[xytblrse]?|m[xytblrse]?|gap(?:-[xy])?|w|h|min-w|min-h|max-w|max-h|size|rounded(?:-[a-z]+)?|space-[xy]|leading|tracking)-(?:\d+(?:\.\d+)?|\[[^\]\s]+\]|xs|sm|md|lg|xl|[2-9]xl|base)(?![\w-])/gu
const control = /<(?:button|input|select|textarea)\b/gu

/** Everything in one file that steps outside the design system, before exceptions. */
function violations(file: string, source: string): Violation[] {
  const code = stripComments(source, file)
  const out: Violation[] = []
  for (const [text] of code.matchAll(hex)) out.push({ kind: 'hex', text })
  // CSS declarations, in style sheets and in CSS strings inside code.
  for (const [, , value = ''] of code.matchAll(/(?<![\w-])(font-size|font)\s*:\s*([^;}`'"]+)/gu)) for (const text of literal(value)) out.push({ kind: 'font-size', text })
  for (const [, , value = ''] of code.matchAll(/(?<![\w-])((?:padding|margin|gap|row-gap|column-gap)(?:-[a-z]+)*)\s*:\s*([^;}`'"]+)/gu)) for (const text of literal(value)) out.push({ kind: 'spacing', text })
  // Style objects in components.
  for (const [, , number = ''] of code.matchAll(/(?<![\w-])(fontSize)\s*:\s*['"`]?(-?\d*\.?\d+)/gu)) if (Number(number) !== 0) out.push({ kind: 'font-size', text: `fontSize: ${number}` })
  for (const [, name = '', number = ''] of code.matchAll(/(?<![\w-])((?:padding|margin)[A-Za-z]*|gap|rowGap|columnGap)\s*:\s*['"`]?(-?\d*\.?\d+)/gu)) if (Number(number) !== 0) out.push({ kind: 'spacing', text: `${name}: ${number}` })
  if (!file.endsWith('.css')) {
    for (const [text] of code.matchAll(tailwind)) out.push({ kind: 'tailwind', text })
    // A checkbox that carries the design system's `le-check` class is the system's own control.
    if (file.endsWith('.tsx') && !file.startsWith('ds/')) for (const match of code.matchAll(control)) if (!/^<input\b[^>]{0,120}le-check/u.test(code.slice(match.index, match.index + 200))) out.push({ kind: 'control', text: match[0] })
  }
  return out
}

const excepted = (file: string, { kind, text }: Violation) => EXCEPTIONS.some(item => item.kind === kind && item.file === file && (item.text === undefined || text.includes(item.text)))

test('the app stays inside the design system', () => {
  const found: string[] = []
  const names = files(root).map(path => relative(root, path))
  for (const file of names.filter(name => !skipped(name))) {
    for (const violation of violations(file, readFileSync(join(root, file), 'utf8'))) if (!excepted(file, violation)) found.push(`${file}: ${violation.kind} ${violation.text}`)
  }
  expect(found).toEqual([])
})

test('every exception names an existing file, a reason and a violation that still occurs', () => {
  for (const item of EXCEPTIONS) {
    expect(item.reason.length).toBeGreaterThan(20)
    const found = violations(item.file, readFileSync(join(root, item.file), 'utf8')).filter(violation => violation.kind === item.kind && (item.text === undefined || violation.text.includes(item.text)))
    expect({ item: `${item.file} ${item.kind}`, used: found.length > 0 }).toEqual({ item: `${item.file} ${item.kind}`, used: true })
  }
})

const kinds = (file: string, source: string) => [...new Set(violations(file, source).map(violation => violation.kind))]
test.each([
  ['a hex colour in a style sheet', 'x.css', '.a { color: #0e6b5e; }', ['hex']],
  ['a short hex colour in code', 'x.tsx', "const c = '#fff'", ['hex']],
  ['a literal font size', 'x.css', '.a { font-size: 15px; }', ['font-size']],
  ['a literal font size in a font shorthand', 'x.css', '.a { font: 600 15px sans-serif; }', ['font-size']],
  ['a font size in a style object', 'x.tsx', '<p style={{ fontSize: 15 }} />', ['font-size']],
  ['literal padding', 'x.css', '.a { padding: 0 var(--space-2) 6px; }', ['spacing']],
  ['literal spacing hidden in calc()', 'x.css', '.a { gap: calc(var(--space-2) + 3px); }', ['spacing']],
  ['literal margin on one side', 'x.css', '.a { margin-inline-start: 1rem; }', ['spacing']],
  ['spacing in a style object', 'x.tsx', "<p style={{ paddingLeft: '8px' }} />", ['spacing']],
  ['Tailwind size classes', 'x.tsx', '<p className="flex gap-2 p-8 text-sm" />', ['tailwind']],
  ['a Tailwind arbitrary value with a variant', 'x.tsx', '<p className="md:w-[320px]" />', ['tailwind']],
  ['a raw button', 'x.tsx', '<button type="button">x</button>', ['control']],
  ['a raw input', 'x.tsx', '<input type="text" />', ['control']],
])('the guard fails on %s', (_, file, source, expected) => {
  expect(kinds(file, source)).toEqual(expected as Kind[])
})

test.each([
  ['a token definition file', () => skipped('styles/tokens.css')],
  ['a test file', () => skipped('mail/mail.test.tsx')],
  ['generated code', () => skipped('api/generated/types.gen.ts')],
  ['a hex colour in a CSS comment', () => kinds('x.css', '/* was #0e6b5e */ .a { color: var(--accent); }')],
  ['a hex colour in a line comment', () => kinds('x.tsx', '// the old #0e6b5e\nconst a = 1')],
  ['an issue reference', () => kinds('x.tsx', 'const a = 1 // see #291')],
  ['a character reference', () => kinds('x.tsx', "const a = '&#39;'")],
  ['tokens, zero and auto', () => kinds('x.css', '.a { font-size: var(--font-size-small); padding: 0 var(--space-2); margin: 0px auto; gap: calc(var(--space-2) + var(--space-1)); }')],
  ['a font size in a comment', () => kinds('x.css', '/* font-size: 15px; */ .a { color: var(--ink); }')],
  ['a class that only looks like a size', () => kinds('x.tsx', '<p className="le-btn-sm le-menu-row-main" />')],
  ['a control inside ds/', () => kinds('ds/Button.tsx', '<button type="button" />')],
  ['a checkbox with the le-check class', () => kinds('x.tsx', '<input className="le-check" type="checkbox" />')],
])('the guard does not fail on %s', (_, run) => {
  const result = run()
  expect(result === true || (Array.isArray(result) && result.length === 0)).toBe(true)
})

test('the exceptions of one kind do not hide a violation in another file', () => {
  expect(excepted('mail/mail-html.ts', { kind: 'hex', text: '#fff' })).toBe(true)
  expect(excepted('mail/MailView.tsx', { kind: 'hex', text: '#fff' })).toBe(false)
  expect(excepted('routes/__root.tsx', { kind: 'hex', text: '#123456' })).toBe(false)
})
