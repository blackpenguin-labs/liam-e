import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'

// DESIGN.md: every colour, size and space comes from tokens.css, every control from `ds/`.
// This guard scans all of `apps/web/src` for the four ways around that: hex colours, literal font
// sizes and spacing, Tailwind size classes, and own controls outside `ds/`.
const root = new URL('..', import.meta.url).pathname

type Kind = 'hex' | 'font-size' | 'spacing' | 'tailwind' | 'control'
type Violation = { kind: Kind; text: string }

/**
 * An allowed exception: one file, the exact matched text and how often it may occur there, and a
 * reason. Any further match in the same file, of any kind or text, fails the guard.
 */
type Exception = { kind: Kind; file: string; text: string; count: number; reason: string }

const mailDocument = 'the mail renderer maps colours of untrusted mail HTML and gives the sandboxed document its own canvas; app tokens do not reach into it'
const offlinePage = 'the offline page is a standalone document; no stylesheet or token is available when the network is gone'
const fallback = 'fallback that runs when no screen is contributed and must work without the ds styles'
const EXCEPTIONS: Exception[] = [
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#ffffff', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#000000', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#ff0000', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#0000ff', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#808080', count: 2, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#161e1c', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#e8efec', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#fff', count: 1, reason: mailDocument },
  { kind: 'hex', file: 'mail/mail-html.ts', text: '#171b1a', count: 1, reason: mailDocument },
  { kind: 'font-size', file: 'mail/mail-html.ts', text: '16px', count: 1, reason: 'the sandboxed mail document is styled without the app stylesheets' },
  { kind: 'spacing', file: 'mail/mail-html.ts', text: '8px', count: 1, reason: 'the sandboxed mail document is styled without the app stylesheets' },
  { kind: 'hex', file: 'pwa/service-worker.ts', text: '#0e6b5e', count: 2, reason: offlinePage },
  { kind: 'font-size', file: 'pwa/service-worker.ts', text: '1.5rem', count: 1, reason: offlinePage },
  { kind: 'spacing', file: 'pwa/service-worker.ts', text: '1.5rem', count: 4, reason: offlinePage },
  { kind: 'spacing', file: 'pwa/service-worker.ts', text: '.7rem', count: 1, reason: offlinePage },
  { kind: 'spacing', file: 'pwa/service-worker.ts', text: '1rem', count: 1, reason: offlinePage },
  { kind: 'hex', file: 'routes/__root.tsx', text: '#0e6b5e', count: 1, reason: 'the theme-color meta tag takes a literal colour for the browser chrome; CSS variables do not resolve there' },
  { kind: 'spacing', file: 'styles/ds.css', text: '16px', count: 1, reason: 'centres a text line on the 16 px icon that follows it; the icon size has no token' },
  { kind: 'spacing', file: 'settings/settings.css', text: '15rem', count: 1, reason: 'the settings page width adds the two column measures to the token gaps; the column measures have no token' },
  { kind: 'spacing', file: 'settings/settings.css', text: '45rem', count: 1, reason: 'the settings page width adds the two column measures to the token gaps; the column measures have no token' },
  { kind: 'tailwind', file: 'not-found.tsx', text: 'gap-2', count: 1, reason: fallback },
  { kind: 'tailwind', file: 'not-found.tsx', text: 'p-8', count: 1, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'gap-2', count: 1, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'gap-4', count: 1, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'p-8', count: 2, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'rounded-md', count: 2, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'px-3', count: 2, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'py-1.5', count: 2, reason: fallback },
  { kind: 'tailwind', file: 'route-error.tsx', text: 'text-sm', count: 3, reason: fallback },
  { kind: 'control', file: 'route-error.tsx', text: '<button', count: 2, reason: 'fallback that runs when no screen is contributed and must work without the ds components' },
  { kind: 'control', file: 'mail/ActionToast.tsx', text: '<button', count: 2, reason: 'text actions in the toast notice use the design system link style; the menu trigger needs the element itself to spread its props on' },
  { kind: 'control', file: 'chat/SlashPicker.tsx', text: '<button', count: 1, reason: 'option row of a listbox; the row holds two lines and a description, which no ds control offers' },
]

function files(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => entry.isDirectory() ? files(join(dir, entry.name)) : [join(dir, entry.name)])
}

/** Whether a file is outside the guard: tests, generated code, the token definitions and anything that is not source. */
function skipped(file: string) {
  return !/\.(css|tsx?)$/u.test(file) || /\.test\.[tj]sx?$/u.test(file) || file.startsWith('api/generated/') || file.startsWith('test/') || file === 'routeTree.gen.ts' || file === 'styles/tokens.css'
}

/** Replaces comments with a space. In code a `//` inside a string is not a comment; a one-line string ends at its line. */
function stripComments(source: string, file: string) {
  if (file.endsWith('.css')) return source.replace(/\/\*[\s\S]*?\*\//gu, ' ')
  let out = ''
  let quote = ''
  for (let i = 0; i < source.length; i++) {
    const char = source[i]!
    const next = source[i + 1]
    if (quote !== '' && char === '\\') { out += char + (next ?? ''); i++; continue }
    if (quote !== '') {
      if (char === quote || (char === '\n' && quote !== '`')) quote = ''
      else if (quote === '`' && char === '/' && next === '*') {
        const end = source.indexOf('*/', i + 2)
        if (end >= 0) { out += ' '; i = end + 1; continue }
      }
      out += char
      continue
    }
    if (char === '/' && next === '*') {
      const end = source.indexOf('*/', i + 2)
      out += ' '
      if (end < 0) break
      i = end + 1
      continue
    }
    if (char === '/' && next === '/' && source[i - 1] !== ':') {
      while (i + 1 < source.length && source[i + 1] !== '\n') i++
      continue
    }
    if (char === '/' && /(?:^|[(,=:[!&|?{};+\-*%~^]|\breturn|\btypeof)$/u.test(out.slice(-40).trimEnd())) {
      // A regex literal: quotes inside it open no string; it ends at the first `/` outside a character class.
      let j = i + 1
      let inClass = false
      for (; j < source.length && source[j] !== '\n'; j++) {
        if (source[j] === '\\') j++
        else if (source[j] === '[') inClass = true
        else if (source[j] === ']') inClass = false
        else if (source[j] === '/' && !inClass) break
      }
      if (source[j] === '/') { out += source.slice(i, j + 1); i = j; continue }
    }
    if (char === '"' || char === "'" || char === '`') quote = char
    out += char
  }
  return out
}

// Every CSS length unit, including viewport, container and font-relative ones.
const unit = /(-?\d*\.?\d+)(px|rem|rex|rch|rlh|ric|rcap|em|ex|ch|ic|lh|cap|pt|pc|cm|mm|in|q|(?:[dsl]?v(?:w|h|i|b|min|max))|cq(?:w|h|i|b|min|max))(?![\w-])/giu
// Full viewport extents (`100dvh`) and one line height (`1lh`) are not spacing choices.
const reference = /^(?:100(?:[dsl]?v(?:w|h|i|b|min|max))|1lh|1rlh)$/iu
const literal = (value: string) => [...value.matchAll(unit)].filter(([, number]) => Number(number) !== 0).map(([text]) => text).filter(text => !reference.test(text))
const hex = /(?<![\w&#])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/giu
const tailwind = /(?<![\w-])(?:[a-z-]+:)*-?(?:text|p[xytblrse]?|m[xytblrse]?|gap(?:-[xy])?|w|h|min-w|min-h|max-w|max-h|size|rounded(?:-[a-z]+)?|space-[xy]|leading|tracking)-(?:\d+(?:\.\d+)?|\[[^\]\s]+\]|xs|sm|md|lg|xl|[2-9]xl|base)(?![\w-])/gu
const control = /<(button|input|select|textarea)\b/gu
const createdControl = /createElement\(\s*['"`](?:button|input|select|textarea)['"`]/gu
// CSS property names, in any case, and the camelCase and bare spellings of a style object.
const gap = '(?:grid-)?(?:row-|column-)?gap'
const cssFont = /(?<![\w-])(?:font-size|font)\s*:\s*([^;}`'"]+)/giu
const cssSpacing = new RegExp(`(?<![\\w-])(?:padding|margin|${gap})(?:-[a-z]+)*\\s*:\\s*([^;}\`'"]+)`, 'giu')
const objectName = '(fontSize|(?:padding|margin)[a-z]*|(?:grid)?(?:row|column)?gap)'
// The key may be quoted: `'fontSize': 15`.
const objectNumber = new RegExp(`(?<![\\w-])['"]?${objectName}['"]?\\s*:\\s*(-?\\d*\\.?\\d+)(?![\\w%.])`, 'giu')
const objectString = new RegExp(`(?<![\\w-])['"]?${objectName}['"]?\\s*:\\s*(['"\`])([^'"\`]*)\\2`, 'giu')

/** The opening tag that starts at `start`: up to its `>`, which a JSX expression in braces or a quoted value cannot end. */
function openingTag(code: string, start: number) {
  let depth = 0
  let quote = ''
  for (let i = start; i < code.length; i++) {
    const char = code[i]!
    if (quote !== '') { if (char === quote) quote = ''; continue }
    if (depth === 0 && (char === '"' || char === "'")) quote = char
    else if (char === '{') depth++
    else if (char === '}') depth--
    else if (char === '>' && depth === 0) return code.slice(start, i)
  }
  return code.slice(start)
}

/** Whether the tag's own class attribute carries the design system's `le-check` class; no other attribute counts. */
function hasCheckClass(tag: string) {
  let classes = ''
  let i = tag.search(/\s/u)
  while (i >= 0 && i < tag.length) {
    while (i < tag.length && /\s/u.test(tag[i]!)) i++
    const name = /^[\w:.-]+/u.exec(tag.slice(i))?.[0]
    if (name === undefined) { i++; continue }
    i += name.length
    while (i < tag.length && /\s/u.test(tag[i]!)) i++
    if (tag[i] !== '=') continue
    i++
    while (i < tag.length && /\s/u.test(tag[i]!)) i++
    const start = i
    let depth = 0
    let quote = ''
    for (; i < tag.length; i++) {
      const char = tag[i]!
      if (quote !== '') { if (char === quote) { quote = ''; if (depth === 0) { i++; break } } continue }
      if (char === '"' || char === "'" || (char === '`' && depth > 0)) quote = char
      else if (char === '{') depth++
      else if (char === '}' && --depth === 0) { i++; break }
      else if (depth === 0 && /\s/u.test(char)) break
    }
    if (name === 'class' || name === 'className') {
      // Only a plain string value counts: "x", 'x', or {"x"} / {'x'} / {`x`}.
      const value = /^(?:"([^"]*)"|'([^']*)'|\{\s*(?:"([^"]*)"|'([^']*)'|`([^`$]*)`)\s*\})$/u.exec(tag.slice(start, i))
      classes = value?.slice(1).find(group => group !== undefined) ?? ''
      break
    }
  }
  return /(?<![\w-])le-check(?![\w-])/u.test(classes)
}

/** Everything in one file that steps outside the design system, before exceptions. */
function violations(file: string, source: string): Violation[] {
  const code = stripComments(source, file)
  const out: Violation[] = []
  const covered: [number, number][] = []
  for (const [text] of code.matchAll(hex)) out.push({ kind: 'hex', text })
  // CSS declarations, in style sheets and in CSS strings inside code.
  for (const match of code.matchAll(cssFont)) for (const text of literal(match[1] ?? '')) { out.push({ kind: 'font-size', text }); covered.push([match.index, match.index + match[0].length]) }
  for (const match of code.matchAll(cssSpacing)) for (const text of literal(match[1] ?? '')) { out.push({ kind: 'spacing', text }); covered.push([match.index, match.index + match[0].length]) }
  // A literal length next to a token inside calc(), in any property; declarations above already counted theirs.
  for (const match of code.matchAll(/calc\(/gu)) {
    if (covered.some(([from, to]) => match.index >= from && match.index < to)) continue
    let depth = 0
    let end = match.index + match[0].length - 1
    for (; end < code.length; end++) {
      if (code[end] === '(') depth++
      else if (code[end] === ')' && --depth === 0) break
    }
    const expression = code.slice(match.index, end + 1)
    if (expression.includes('var(--')) for (const text of literal(expression)) out.push({ kind: 'spacing', text })
  }
  if (file.endsWith('.css')) {
    for (const [, classes = ''] of code.matchAll(/@apply\s+([^;}]+)/gu)) for (const [text] of classes.matchAll(tailwind)) out.push({ kind: 'tailwind', text })
  } else {
    // Style objects in components.
    for (const [, name = '', number = ''] of code.matchAll(objectNumber)) if (Number(number) !== 0) out.push({ kind: /^fontsize$/iu.test(name) ? 'font-size' : 'spacing', text: `${name}: ${number}` })
    for (const [, name = '', , value = ''] of code.matchAll(objectString)) for (const text of literal(value)) out.push({ kind: /^fontsize$/iu.test(name) ? 'font-size' : 'spacing', text })
    for (const [text] of code.matchAll(tailwind)) out.push({ kind: 'tailwind', text })
    if (!file.startsWith('ds/')) {
      // A checkbox that carries the design system's `le-check` class is the system's own control.
      if (file.endsWith('.tsx')) for (const match of code.matchAll(control)) if (!(match[1] === 'input' && hasCheckClass(openingTag(code, match.index)))) out.push({ kind: 'control', text: match[0] })
      for (const [text] of code.matchAll(createdControl)) out.push({ kind: 'control', text })
    }
  }
  return out
}

/** The violations of a file that no exception covers: an exception covers its exact text as often as its count says. */
function unexcepted(file: string, found: Violation[], exceptions: Exception[] = EXCEPTIONS) {
  const budget = exceptions.filter(item => item.file === file).map(item => ({ ...item, left: item.count }))
  const rest: Violation[] = []
  for (const violation of found) {
    const item = budget.find(entry => entry.kind === violation.kind && entry.text === violation.text && entry.left > 0)
    if (item) item.left--
    else rest.push(violation)
  }
  return rest
}

test('the app stays inside the design system', () => {
  const found: string[] = []
  const names = files(root).map(path => relative(root, path))
  for (const file of names.filter(name => !skipped(name))) {
    for (const violation of unexcepted(file, violations(file, readFileSync(join(root, file), 'utf8')))) found.push(`${file}: ${violation.kind} ${violation.text}`)
  }
  expect(found).toEqual([])
})

test('every exception names an existing file, a reason and exactly the matches it allows', () => {
  const seen = new Set<string>()
  for (const item of EXCEPTIONS) {
    const label = `${item.file} ${item.kind} ${item.text}`
    expect(item.reason.length).toBeGreaterThan(20)
    expect({ label, duplicate: seen.has(label) }).toEqual({ label, duplicate: false })
    seen.add(label)
    const found = violations(item.file, readFileSync(join(root, item.file), 'utf8')).filter(violation => violation.kind === item.kind && violation.text === item.text)
    expect({ label, count: found.length }).toEqual({ label, count: item.count })
  }
})

const kinds = (file: string, source: string) => [...new Set(violations(file, source).map(violation => violation.kind))]
test.each([
  ['a hex colour in a style sheet', 'x.css', '.a { color: #0e6b5e; }', ['hex']],
  ['a short hex colour in code', 'x.tsx', "const c = '#fff'", ['hex']],
  ['a hex colour after a // inside a string', 'x.ts', "const a = 'a // b'; const c = '#fff'", ['hex']],
  ['a literal font size', 'x.css', '.a { font-size: 15px; }', ['font-size']],
  ['a literal font size with an upper case property', 'x.css', '.a { FONT-SIZE: 15px; }', ['font-size']],
  ['a literal font size in a font shorthand', 'x.css', '.a { font: 600 15px sans-serif; }', ['font-size']],
  ['a font size in a style object', 'x.tsx', '<p style={{ fontSize: 15 }} />', ['font-size']],
  ['a font size string in a style object', 'x.tsx', "<p style={{ fontSize: '1.2rem' }} />", ['font-size']],
  ['literal padding', 'x.css', '.a { padding: 0 var(--space-2) 6px; }', ['spacing']],
  ['literal padding with an upper case property', 'x.css', '.a { PADDING: 6px; }', ['spacing']],
  ['literal spacing hidden in calc()', 'x.css', '.a { gap: calc(var(--space-2) + 3px); }', ['spacing']],
  ['a literal next to a token inside calc() of another property', 'x.css', '.a { width: calc(var(--space-2) + 3px); }', ['spacing']],
  ['a literal next to a token inside calc() in a template literal', 'x.ts', 'const a = `inset: calc(var(--space-2) + 3px)`', ['spacing']],
  ['literal margin on one side', 'x.css', '.a { margin-inline-start: 1rem; }', ['spacing']],
  ['literal grid-gap', 'x.css', '.a { grid-gap: 6px; }', ['spacing']],
  ['literal grid-row-gap', 'x.css', '.a { grid-row-gap: 6px; }', ['spacing']],
  ['literal grid-column-gap', 'x.css', '.a { grid-column-gap: 6px; }', ['spacing']],
  ['spacing in a style object', 'x.tsx', "<p style={{ paddingLeft: '8px' }} />", ['spacing']],
  ['a numeric margin in a style object', 'x.tsx', '<p style={{ marginTop: 8 }} />', ['spacing']],
  ['a margin shorthand string in a style object', 'x.tsx', "<p style={{ margin: '0 8px' }} />", ['spacing']],
  ['a quoted font size key in a style object', 'x.tsx', "<p style={{ 'fontSize': 15 }} />", ['font-size']],
  ['a double-quoted margin key in a style object', 'x.tsx', '<p style={{ "marginTop": 4 }} />', ['spacing']],
  ['a viewport unit gap', 'x.css', '.a { gap: 2vw; }', ['spacing']],
  ['a viewport unit next to a token in calc()', 'x.css', '.a { gap: calc(var(--space-2) + 2vw); }', ['spacing']],
  ['a container unit padding', 'x.css', '.a { padding: 3cqw; }', ['spacing']],
  ['an input with le-check only inside another attribute value', 'x.tsx', "<input type=\"checkbox\" title={'className=\"le-check\"'} />", ['control']],
  ['Tailwind size classes', 'x.tsx', '<p className="flex gap-2 p-8 text-sm" />', ['tailwind']],
  ['a Tailwind arbitrary value with a variant', 'x.tsx', '<p className="md:w-[320px]" />', ['tailwind']],
  ['Tailwind size classes in @apply', 'x.css', '.a { @apply flex p-4 text-sm; }', ['tailwind']],
  ['a raw button', 'x.tsx', '<button type="button">x</button>', ['control']],
  ['a raw input', 'x.tsx', '<input type="text" />', ['control']],
  ['an input that only names le-check in another attribute', 'x.tsx', '<input type="checkbox" aria-label="le-check" />', ['control']],
  ['an input whose class only contains le-check as part of a word', 'x.tsx', '<input className="not-le-check" type="checkbox" />', ['control']],
  ['a button created with createElement in code', 'x.ts', "const b = document.createElement('button')", ['control']],
  ['an input created with React createElement', 'x.tsx', "createElement('input', { type: 'text' })", ['control']],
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
  ['a calc() without a literal length', () => kinds('x.css', '.a { width: calc(100% - 2 * var(--space-2)); }')],
  ['a class that only looks like a size', () => kinds('x.tsx', '<p className="le-btn-sm le-menu-row-main" />')],
  ['a control inside ds/', () => kinds('ds/Button.tsx', '<button type="button" />')],
  ['createElement of an element that is not a control', () => kinds('x.ts', "const a = document.createElement('div')")],
  ['a hex colour in a comment after a regex with quotes', () => kinds('x.ts', 'const q = /["\']/; // #fff')],
  ['a full viewport height in calc() with a token', () => kinds('x.css', '.a { max-height: calc(100dvh - 2 * var(--space-2)); }')],
  ['a checkbox with the le-check class',() => kinds('x.tsx', '<input className="le-check" type="checkbox" />')],
  ['a multi-line checkbox with the le-check class and a handler', () => kinds('x.tsx', '<input\n  className="le-check"\n  onChange={event => toggle(event.target.checked)}\n/>')],
])('the guard does not fail on %s', (_, run) => {
  const result = run()
  expect(result === true || (Array.isArray(result) && result.length === 0)).toBe(true)
})

test('an exception covers its exact text as often as its count says, nothing else in the file', () => {
  const exceptions: Exception[] = [{ kind: 'hex', file: 'a.css', text: '#abc', count: 1, reason: 'a reason that is long enough' }]
  const hexOf = (text: string): Violation => ({ kind: 'hex', text })
  expect(unexcepted('a.css', [hexOf('#abc')], exceptions)).toEqual([])
  expect(unexcepted('a.css', [hexOf('#abc'), hexOf('#abc')], exceptions)).toEqual([hexOf('#abc')])
  expect(unexcepted('a.css', [hexOf('#abd')], exceptions)).toEqual([hexOf('#abd')])
  expect(unexcepted('a.css', [{ kind: 'spacing', text: '#abc' }], exceptions)).toEqual([{ kind: 'spacing', text: '#abc' }])
  expect(unexcepted('b.css', [hexOf('#abc')], exceptions)).toEqual([hexOf('#abc')])
})

test('the real exceptions do not hide a further match in their file', () => {
  expect(unexcepted('routes/__root.tsx', [{ kind: 'hex', text: '#0e6b5e' }])).toEqual([])
  expect(unexcepted('routes/__root.tsx', [{ kind: 'hex', text: '#0e6b5e' }, { kind: 'hex', text: '#0e6b5e' }])).toHaveLength(1)
  expect(unexcepted('routes/__root.tsx', [{ kind: 'hex', text: '#123456' }])).toHaveLength(1)
  expect(unexcepted('mail/MailView.tsx', [{ kind: 'hex', text: '#fff' }])).toHaveLength(1)
})
