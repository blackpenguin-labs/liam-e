import { expect, test } from 'bun:test'
import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { parse, type Root } from 'postcss'
import * as ts from 'typescript'

// DESIGN.md: every colour, size and space comes from tokens.css, every control from `ds/`.
// This guard scans all of `apps/web/src` for the ways around that: hex colours, literal z-index values, literal font
// sizes and spacing, Tailwind size classes, and own controls outside `ds/`. Style sheets are read
// with postcss and code with the TypeScript compiler API, so comments and regex literals are never
// scanned and a string is only ever read as a string.
const root = new URL('..', import.meta.url).pathname

type Kind = 'hex' | 'font-size' | 'spacing' | 'z-index' | 'tailwind' | 'control'
type Violation = { kind: Kind; text: string }

/**
 * An allowed exception: one file, the exact matched text and how often it may occur there, and a
 * reason. Any further match in the same file, of any kind or text, fails the guard.
 */
type Exception = { kind: Kind; file: string; text: string; count: number; reason: string }

const mailDocument = 'the mail renderer maps colours of untrusted mail HTML and gives the sandboxed document its own canvas; app tokens do not reach into it'
const offlinePage = 'the offline page is a standalone document; no stylesheet or token is available when the network is gone'
const fallback = 'fallback that runs when no screen is contributed and must work without the ds styles'
const viewportCap = 'caps the box at the viewport width or height minus token gaps; the viewport extent has no token'
const lineHeight = 'one line of text, used to centre a target on the line; the line height has no token'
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
  { kind: 'spacing', file: 'styles/ds.css', text: '1lh', count: 1, reason: lineHeight },
  { kind: 'spacing', file: 'styles/ds-app.css', text: '1lh', count: 2, reason: lineHeight },
  { kind: 'spacing', file: 'styles/ds-app.css', text: '100dvh', count: 1, reason: viewportCap },
  { kind: 'spacing', file: 'styles/ds-app.css', text: '100vw', count: 2, reason: viewportCap },
  { kind: 'spacing', file: 'chat/composer-skills.css', text: '100vw', count: 2, reason: viewportCap },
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

// Every CSS length unit, including viewport, container and font-relative ones. No unit is exempt:
// a formula that needs one is an exception for its file and exact text.
const unit = /(-?\d*\.?\d+)(px|rem|rex|rch|rlh|ric|rcap|em|ex|ch|ic|lh|cap|pt|pc|cm|mm|in|q|(?:[dsl]?v(?:w|h|i|b|min|max))|cq(?:w|h|i|b|min|max))(?![\w-])/giu
const literal = (value: string) => [...value.matchAll(unit)].filter(([, number]) => Number(number) !== 0).map(([text]) => text)
const hex = /(?<![\w&#])#(?:[0-9a-f]{8}|[0-9a-f]{6}|[0-9a-f]{3,4})(?![\w-])/giu
const tailwind = /(?<![\w-])(?:[a-z-]+:)*-?(?:text|p[xytblrse]?|m[xytblrse]?|gap(?:-[xy])?|w|h|min-w|min-h|max-w|max-h|size|rounded(?:-[a-z]+)?|space-[xy]|leading|tracking)-(?:\d+(?:\.\d+)?|\[[^\]\s]+\]|xs|sm|md|lg|xl|[2-9]xl|base)(?![\w-])/gu
const controls = new Set(['button', 'input', 'select', 'textarea'])
// CSS property names, in any case: font size and spacing.
const fontProperty = /^(?:font-size|font)$/u
const spacingProperty = /^(?:padding|margin|(?:grid-)?(?:row-|column-)?gap)(?:-[a-z]+)*$/u
// The same properties as the keys of a style object.
const styleKey = /^(?:fontSize|(?:padding|margin)[a-z]*|(?:grid)?(?:row|column)?gap)$/iu

/** The literal lengths inside every `calc()` of a value that also holds a token. */
function calcLiterals(value: string) {
  const out: string[] = []
  const lower = value.toLowerCase()
  for (let start = lower.indexOf('calc('); start >= 0; start = lower.indexOf('calc(', start + 1)) {
    let depth = 0
    let end = start + 4
    for (; end < value.length; end++) {
      if (value[end] === '(') depth++
      else if (value[end] === ')' && --depth === 0) break
    }
    const expression = value.slice(start, end + 1)
    if (expression.includes('var(--')) out.push(...literal(expression))
    start = end
  }
  return out
}

/** The font size and spacing violations of one declaration; a literal length next to a token inside calc() counts as spacing in any property. */
function declaration(prop: string, value: string): Violation[] {
  const name = prop.toLowerCase()
  if (name === 'z-index' && /^[+-]?\d+$/u.test(value.trim())) return [{ kind: 'z-index', text: value.trim() }]
  if (fontProperty.test(name)) return literal(value).map(text => ({ kind: 'font-size', text }))
  if (spacingProperty.test(name)) return literal(value).map(text => ({ kind: 'spacing', text }))
  return calcLiterals(value).map(text => ({ kind: 'spacing', text }))
}

/** The violations on the syntax tree of a style sheet: declarations and `@apply`; comments are not part of the tree. */
function sheet(tree: Root, withHex: boolean) {
  const found: Violation[] = []
  let declarations = 0
  tree.walkDecls(decl => {
    declarations++
    found.push(...declaration(decl.prop, decl.value))
    if (withHex) for (const [text] of decl.value.matchAll(hex)) found.push({ kind: 'hex', text })
  })
  tree.walkAtRules(rule => {
    if (/^apply$/iu.test(rule.name)) for (const [text] of rule.params.matchAll(tailwind)) found.push({ kind: 'tailwind', text })
  })
  return { found, declarations }
}

/** CSS written in a string: the content of its `<style>` elements, or else the string as the body of a rule. A string that is not CSS parses to nothing. */
function embeddedCss(text: string): Violation[] {
  const styles = [...text.matchAll(/<style\b[^>]*>([\s\S]*?)<\/style>/giu)].map(match => match[1] ?? '')
  const found: Violation[] = []
  let declarations = 0
  for (const source of styles.length > 0 ? styles : [`a{${text}}`]) {
    try {
      const result = sheet(parse(source), false)
      found.push(...result.found)
      declarations += result.declarations
    } catch {
      // Not CSS.
    }
  }
  // A bare value such as `calc(var(--space-2) + 3px)` has no declaration around it.
  if (declarations === 0) found.push(...calcLiterals(text).map((length): Violation => ({ kind: 'spacing', text: length })))
  return found
}

const unwrap = (node: ts.Expression): ts.Expression => ts.isParenthesizedExpression(node) || ts.isAsExpression(node) || ts.isSatisfiesExpression(node) ? unwrap(node.expression) : node
const isText = (node: ts.Node): node is ts.StringLiteral | ts.NoSubstitutionTemplateLiteral => ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)
const joint = '\u0000'

/** The static text of a class attribute's value, with `\0` where a template expression stands; any other expression is not text. */
function classText(initializer: ts.JsxAttribute['initializer']): string {
  if (initializer === undefined) return ''
  if (ts.isStringLiteral(initializer)) return initializer.text
  if (!ts.isJsxExpression(initializer) || initializer.expression === undefined) return ''
  const value = unwrap(initializer.expression)
  if (isText(value)) return value.text
  if (ts.isTemplateExpression(value)) return value.head.text + value.templateSpans.map(span => joint + span.literal.text).join('')
  return ''
}

/** Whether the element's own `class` or `className` attribute carries the design system's `le-check` class; no other attribute counts. */
function hasCheckClass(attributes: ts.JsxAttributes) {
  for (const attribute of attributes.properties) {
    if (!ts.isJsxAttribute(attribute) || !ts.isIdentifier(attribute.name) || (attribute.name.text !== 'class' && attribute.name.text !== 'className')) continue
    return /(?<![\w\u0000-])le-check(?![\w\u0000-])/u.test(classText(attribute.initializer))
  }
  return false
}

/** The violations on the syntax tree of a TypeScript or TSX file: string literals, style object properties, JSX elements and calls. */
function code(file: string, source: string): Violation[] {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true, file.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const found: Violation[] = []
  // Strings that a style object property already read.
  const read = new Set<ts.Node>()
  const strings = (node: ts.Node, parts: string[]) => {
    // CSS comments inside an embedded `<style>` element are not scanned.
    const plain = parts.join(' ').replace(/(<style\b[^>]*>)([\s\S]*?)(<\/style>)/giu, (_all, open: string, body: string, close: string) => open + body.replace(/\/\*[\s\S]*?\*\//gu, ' ') + close)
    for (const [text] of plain.matchAll(hex)) found.push({ kind: 'hex', text })
    for (const [text] of plain.matchAll(tailwind)) found.push({ kind: 'tailwind', text })
    if (!read.has(node)) found.push(...embeddedCss(parts.join('--i:0')))
  }
  const visit = (node: ts.Node) => {
    if (isText(node)) strings(node, [node.text])
    else if (ts.isTemplateExpression(node)) strings(node, [node.head.text, ...node.templateSpans.map(span => span.literal.text)])
    else if (ts.isPropertyAssignment(node) && (ts.isIdentifier(node.name) || isText(node.name)) && node.name.text === 'zIndex') {
      const value = unwrap(node.initializer)
      if (ts.isNumericLiteral(value) || (ts.isPrefixUnaryExpression(value) && ts.isNumericLiteral(value.operand)) || (isText(value) && /^[+-]?\d+$/u.test(value.text.trim()))) {
        found.push({ kind: 'z-index', text: value.getText(tree) })
        if (isText(value)) read.add(value)
      }
    } else if (ts.isPropertyAssignment(node) && (ts.isIdentifier(node.name) || isText(node.name)) && styleKey.test(node.name.text)) {
      const name = node.name.text
      const kind = /^fontsize$/iu.test(name) ? 'font-size' : 'spacing'
      const value = unwrap(node.initializer)
      const number = ts.isPrefixUnaryExpression(value) && ts.isNumericLiteral(value.operand) ? value.operand : value
      if (ts.isNumericLiteral(number)) { if (Number(number.text) !== 0) found.push({ kind, text: `${name}: ${value.getText(tree)}` }) }
      else if (isText(value)) { read.add(value); for (const text of literal(value.text)) found.push({ kind, text }) }
      else if (ts.isTemplateExpression(value)) {
        // A template with placeholders is still checked under its property name.
        read.add(value)
        for (const text of literal([value.head.text, ...value.templateSpans.map(span => span.literal.text)].join(' '))) found.push({ kind, text })
      }
    } else if (!file.startsWith('ds/')) {
      // A checkbox that carries the design system's `le-check` class is the system's own control.
      if ((ts.isJsxOpeningElement(node) || ts.isJsxSelfClosingElement(node)) && ts.isIdentifier(node.tagName) && controls.has(node.tagName.text)) {
        if (!(node.tagName.text === 'input' && hasCheckClass(node.attributes))) found.push({ kind: 'control', text: `<${node.tagName.text}` })
      } else if (ts.isCallExpression(node) && (ts.isIdentifier(node.expression) ? node.expression.text : ts.isPropertyAccessExpression(node.expression) ? node.expression.name.text : '') === 'createElement') {
        const first = node.arguments[0]
        if (first !== undefined && isText(first) && controls.has(first.text)) found.push({ kind: 'control', text: `createElement(${first.text})` })
      }
    }
    ts.forEachChild(node, visit)
  }
  visit(tree)
  return found
}

/** Everything in one file that steps outside the design system, before exceptions. */
function violations(file: string, source: string): Violation[] {
  return file.endsWith('.css') ? sheet(parse(source), true).found : code(file, source)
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
  ['a hex colour in a template literal', 'x.ts', 'const c = `color: #fff ${a}`', ['hex']],
  ['a literal z-index', 'x.css', '.a { z-index: 1; }', ['z-index']],
  ['a literal z-index in a style object', 'x.tsx', '<p style={{ zIndex: 0 }} />', ['z-index']],
  ['a literal z-index in a CSS string', 'x.ts', "const a = 'z-index: -1'", ['z-index']],
  ['a literal font size', 'x.css', '.a { font-size: 15px; }', ['font-size']],
  ['a literal font size with an upper case property', 'x.css', '.a { FONT-SIZE: 15px; }', ['font-size']],
  ['a literal font size in a font shorthand', 'x.css', '.a { font: 600 15px sans-serif; }', ['font-size']],
  ['a font size in a style object', 'x.tsx', '<p style={{ fontSize: 15 }} />', ['font-size']],
  ['a font size string in a style object', 'x.tsx', "<p style={{ fontSize: '1.2rem' }} />", ['font-size']],
  ['a font size in a CSS string', 'x.ts', "const a = 'font-size: 15px'", ['font-size']],
  ['a font size in a style element of a string', 'x.ts', 'const a = `<style>h1 { font-size: 1.5rem; }</style>`', ['font-size']],
  ['literal padding', 'x.css', '.a { padding: 0 var(--space-2) 6px; }', ['spacing']],
  ['literal padding with an upper case property', 'x.css', '.a { PADDING: 6px; }', ['spacing']],
  ['literal spacing hidden in calc()', 'x.css', '.a { gap: calc(var(--space-2) + 3px); }', ['spacing']],
  ['a literal next to a token inside calc() of another property', 'x.css', '.a { width: calc(var(--space-2) + 3px); }', ['spacing']],
  ['a literal next to a token inside calc() in a template literal', 'x.ts', 'const a = `inset: calc(var(--space-2) + 3px)`', ['spacing']],
  ['a literal next to a token inside a bare calc() string', 'x.ts', "const a = 'calc(var(--space-2) + 3px)'", ['spacing']],
  ['literal margin on one side', 'x.css', '.a { margin-inline-start: 1rem; }', ['spacing']],
  ['literal grid-gap', 'x.css', '.a { grid-gap: 6px; }', ['spacing']],
  ['literal grid-row-gap', 'x.css', '.a { grid-row-gap: 6px; }', ['spacing']],
  ['literal grid-column-gap', 'x.css', '.a { grid-column-gap: 6px; }', ['spacing']],
  ['spacing in a style object', 'x.tsx', "<p style={{ paddingLeft: '8px' }} />", ['spacing']],
  ['a numeric margin in a style object', 'x.tsx', '<p style={{ marginTop: 8 }} />', ['spacing']],
  ['a negative margin in a style object', 'x.tsx', '<p style={{ marginTop: -8 }} />', ['spacing']],
  ['a margin shorthand string in a style object', 'x.tsx', "<p style={{ margin: '0 8px' }} />", ['spacing']],
  ['a quoted font size key in a style object', 'x.tsx', "<p style={{ 'fontSize': 15 }} />", ['font-size']],
  ['a double-quoted margin key in a style object', 'x.tsx', '<p style={{ "marginTop": 4 }} />', ['spacing']],
  ['a template with a placeholder in a style object property', 'x.tsx', '<p style={{ padding: `8px ${horizontal}` }} />', ['spacing']],
  ['a viewport unit gap', 'x.css', '.a { gap: 2vw; }', ['spacing']],
  ['a viewport unit next to a token in calc()', 'x.css', '.a { gap: calc(var(--space-2) + 2vw); }', ['spacing']],
  ['a container unit padding', 'x.css', '.a { padding: 3cqw; }', ['spacing']],
  ['a line height unit padding', 'x.css', '.a { padding-block: 1lh; }', ['spacing']],
  ['a full viewport width in a gap formula', 'x.css', '.a { gap: calc(100vw / 20); }', ['spacing']],
  ['a full viewport height next to a token in calc()', 'x.css', '.a { max-height: calc(100dvh - 2 * var(--space-2)); }', ['spacing']],
  ['an input with le-check only inside another attribute value', 'x.tsx', "<input type=\"checkbox\" title={'className=\"le-check\"'} />", ['control']],
  ['an input with le-check only in a spread object', 'x.tsx', "<input {...{ title: 'className=\"le-check\"' }} />", ['control']],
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
  ['layer variable definitions', () => kinds('x.css', ':root { --le-z-raised: 1; } .a { z-index: var(--le-z-raised); }')],
  ['a z-index in a comment', () => kinds('x.css', '/* z-index: 1; */ .a { z-index: auto; }')],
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
  ['a hex colour in a comment after a regex test in an arrow function', () => kinds('x.ts', 'values.filter(v => /["\']/.test(v)) // #fff')],
  ['a CSS comment in an embedded stylesheet', () => kinds('x.ts', 'const a = `<style>/* Use #fff for the preview. */ p { color: var(--ink); }</style>`')],
  ['a style key that only ends in Margin', () => kinds('x.ts', "const a = { rootMargin: '200px' }")],
  ['a checkbox with the le-check class', () => kinds('x.tsx', '<input className="le-check" type="checkbox" />')],
  ['a checkbox with the le-check class and a template expression', () => kinds('x.tsx', '<input type="checkbox" className={`le-check ${extraClass}`} />')],
  ['a checkbox with the le-check class in braces', () => kinds('x.tsx', '<input type="checkbox" class={"le-check"} />')],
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
  expect(unexcepted('styles/ds-app.css', [{ kind: 'spacing', text: '100vw' }, { kind: 'spacing', text: '100vw' }, { kind: 'spacing', text: '100vw' }])).toHaveLength(1)
})
