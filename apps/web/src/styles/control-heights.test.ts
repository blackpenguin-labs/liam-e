import { expect, test } from 'bun:test'
import { readdirSync } from 'node:fs'
import { join, relative } from 'node:path'
import { parse, type AtRule, type Container, type Declaration, type Rule } from 'postcss'

// DESIGN.md §6 and §7.2: controls are control-height (38 px) tall; the 44 px of control-height-lg
// is the touch target for a coarse pointer, which ds.css already gives every base control.
// A stylesheet that sets it without `pointer: coarse` makes one view taller than the rest.
const root = new URL('..', import.meta.url).pathname
const control = /\.le-(btn|chip|icon-btn|send|link)(?![\w-])/u
// Navigation items and conversation rows are controls too: they may not set a literal height either.
const row = /\.le-(nav-item|conv)(?![\w-])/u
const large = /^\s*var\(--control-height-lg\)/u
// The reader bottom bar is mobile-only. Quick filing has an explicit narrow-screen exception.
const allowed = new Set(['.le-mail-bottom .le-btn'])
const mobileAllowed = new Set(['.le-quick-actions .le-btn', '.le-menu--mailrow .le-menu-item'])

function files(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => entry.isDirectory() ? files(join(dir, entry.name)) : entry.name.endsWith('.css') ? [join(dir, entry.name)] : [])
}

/** Splits at top-level commas, ignoring those inside parentheses or brackets. */
function list(text: string) {
  const parts: string[] = []
  let depth = 0, start = 0
  for (let i = 0; i < text.length; i++) {
    const char = text[i]
    if (char === '(' || char === '[') depth++
    else if (char === ')' || char === ']') depth--
    else if (char === ',' && depth === 0) { parts.push(text.slice(start, i)); start = i + 1 }
  }
  return [...parts, text.slice(start)].map(part => part.trim().replace(/\s+/gu, ' ')).filter(Boolean)
}

/** The compound a selector styles: after the last top-level combinator, without :has() and :not() arguments. */
function subject(selector: string) {
  let depth = 0, start = 0
  for (let i = 0; i < selector.length; i++) {
    const char = selector[i]!
    if (char === '(' || char === '[') depth++
    else if (char === ')' || char === ']') depth--
    else if (depth === 0 && /[\s>+~]/u.test(char)) start = i + 1
  }
  return selector.slice(start).replace(/:(?:has|not)\((?:[^()]|\([^()]*\))*\)/gu, '')
}

/** True when one enclosing @media applies only to a coarse pointer: every query of its list requires it. A query with `not` counts as not coarse. */
function coarse(chain: string[]) {
  return chain.some(prelude => {
    const query = /^@media\s+(.+)$/su.exec(prelude)?.[1]
    return query !== undefined && list(query).every(part => /\(\s*pointer\s*:\s*coarse\s*\)/u.test(part) && !/(^|[\s(])not[\s(]/u.test(part))
  })
}

/** An exception is safe only when every alternative requires a narrow screen or coarse pointer. */
function mobileOrCoarse(chain: string[]) {
  return chain.some(prelude => {
    const query = /^@media\s+(.+)$/su.exec(prelude)?.[1]
    return query !== undefined && list(query).every(part => (/\(\s*max-width\s*:\s*639px\s*\)/u.test(part) || /\(\s*pointer\s*:\s*coarse\s*\)/u.test(part)) && !/(^|[\s(])not[\s(]/u.test(part))
  })
}

/** The enclosing at-rules of a rule, outermost first, as `@name params`. */
function enclosing(rule: Rule) {
  const out: string[] = []
  for (let node = rule.parent as Container | undefined; node !== undefined && node.type !== 'root'; node = node.parent as Container | undefined) {
    if (node.type === 'atrule') out.unshift(`@${(node as AtRule).name} ${(node as AtRule).params}`)
  }
  return out
}

/** The rules of a style sheet that have a declaration of `wanted`, with their selector parts and enclosing at-rules. Comments are not part of the syntax tree. */
function rulesWith(css: string, wanted: (declaration: Declaration) => boolean) {
  const out: { parts: string[]; chain: string[] }[] = []
  parse(css).walkRules(rule => {
    if (rule.some(node => node.type === 'decl' && wanted(node))) out.push({ parts: list(rule.selector), chain: enclosing(rule) })
  })
  return out
}

/** Rules giving a control the large height outside a coarse pointer. */
function offending(css: string) {
  const out: string[] = []
  for (const { parts, chain } of rulesWith(css, declaration => /^(?:min-)?height$/iu.test(declaration.prop) && large.test(declaration.value)) ) {
    if (!coarse(chain)) out.push(...parts.filter(part => control.test(subject(part)) && !allowed.has(part) && !(mobileAllowed.has(part) && mobileOrCoarse(chain))))
  }
  return out
}

test('no stylesheet makes a control 44 px tall outside a coarse pointer', async () => {
  const found: string[] = []
  for (const file of files(root)) found.push(...offending(await Bun.file(file).text()).map(part => `${relative(root, file)}: ${part}`))
  expect(found).toEqual([])
})

const rule = (selector: string) => `${selector} { display: flex; min-height: var(--control-height-lg); }`
test.each([
  ['an unconditional control', rule('.le-settings .le-btn'), ['.le-settings .le-btn']],
  ['height instead of min-height, with a state', rule('.x .le-chip:hover').replace('min-height', 'height'), ['.x .le-chip:hover']],
  ['the control inside :is()', rule('.x :is(.le-btn, .y)'), ['.x :is(.le-btn, .y)']],
  ['one control of a selector list', rule('.x .y, .x .le-link'), ['.x .le-link']],
  ['a comment mentioning the pointer', `/* (pointer: coarse) */ ${rule('.x .le-send')}`, ['.x .le-send']],
  ['a media list that also matches a fine pointer', `@media (pointer: coarse), (pointer: fine) { ${rule('.x .le-btn')} }`, ['.x .le-btn']],
  ['a negated coarse query', `@media not all and (pointer: coarse) { ${rule('.x .le-btn')} }`, ['.x .le-btn']],
  ['a coarse pointer', `@media (pointer: coarse) { ${rule('.x .le-btn')} }`, []],
  ['a coarse pointer and width', `@media (pointer: coarse) and (max-width: 639px) { ${rule('.x .le-btn')} }`, []],
  ['a coarse pointer nested in another media rule', `@media (min-width: 640px) { @media (pointer: coarse) { ${rule('.x .le-icon-btn')} } }`, []],
  ['a container that has a control', rule('.panel:has(.le-btn)'), []],
  ['an element that is not a control', rule('.le-btn-group, .x:not(.le-chip)'), []],
  ['a max-height', '.x .le-btn { max-height: var(--control-height-lg); }', []],
  ['the allowed mobile bar', rule('.le-mail-bottom .le-btn'), []],
])('the guard handles %s', (_, css, expected) => {
  expect(offending(css)).toEqual(expected)
})


// Dense in-row controls that predate the three heights; they are 24 and 20 px and need a layout decision of their own.
const dense = new Set(['.le-mailrow-actions .le-icon-btn', '.le-mailrow-actions .le-quick-actions .le-btn', '.le-month-more.le-btn'])

// A literal length in any CSS unit, wherever it stands in the value: `max(var(--control-height), 4dvh)` has one too.
const length = /(-?\d*\.?\d+)(?:px|rem|rex|rch|rlh|ric|rcap|em|ex|ch|ic|lh|cap|pt|pc|cm|mm|in|q|[dsl]?v(?:w|h|i|b|min|max)|cq(?:w|h|i|b|min|max))(?![\w-])/giu
const hasLiteralLength = (value: string) => [...value.matchAll(length)].some(([, number]) => Number(number) !== 0)

/** Rules of a control that set a literal height or min-height, alone or inside a function, instead of a control-height token. */
function literal(css: string) {
  const out: string[] = []
  for (const { parts } of rulesWith(css, declaration => /^(?:min-)?height$/iu.test(declaration.prop) && hasLiteralLength(declaration.value))) {
    out.push(...parts.filter(part => (control.test(subject(part)) || row.test(subject(part))) && !dense.has(part)))
  }
  return out
}

test('control rules take their heights from the three tokens, never a literal', async () => {
  const found: string[] = []
  for (const file of files(root)) found.push(...literal(await Bun.file(file).text()).map(part => `${relative(root, file)}: ${part}`))
  expect(found).toEqual([])
  const tokens = await Bun.file(new URL('./tokens.css', import.meta.url)).text()
  for (const [name, px] of [['control-height-sm', 32], ['control-height', 38], ['control-height-lg', 44]] as const) expect(tokens).toContain(`--${name}: ${px}px;`)
})

test('the literal-height guard flags controls only', () => {
  expect(literal('.x .le-chip { min-height: 36px; }')).toEqual(['.x .le-chip'])
  expect(literal('.le-send { width: 40px; height: 40px; }')).toEqual(['.le-send'])
  expect(literal('.le-conv { min-height: 36px; }')).toEqual(['.le-conv'])
  expect(literal('.le-side .le-nav-item { height: 40px; }')).toEqual(['.le-side .le-nav-item'])
  expect(literal('.x .le-chip { min-height: 36.5px; }')).toEqual(['.x .le-chip'])
  expect(literal('.x .le-btn { height: 2.5rem; }')).toEqual(['.x .le-btn'])
  expect(literal('.le-nav-item { min-height: .5em; }')).toEqual(['.le-nav-item'])
  expect(literal('.x .le-btn { min-height: 4dvh; }')).toEqual(['.x .le-btn'])
  expect(literal('.le-nav-item { min-height: max(var(--control-height), 4dvh); }')).toEqual(['.le-nav-item'])
  expect(literal('/* .le-nav-item { min-height: 40px; } */ .le-nav-item { min-height: var(--control-height); }')).toEqual([])
  expect(literal('.x .le-chip { height: 5vw; }')).toEqual(['.x .le-chip'])
  expect(literal('.le-conv-title { min-height: 36px; }')).toEqual([])
  expect(literal('.le-conv { min-height: var(--control-height); }')).toEqual([])
  expect(literal('.le-chip { min-height: var(--control-height); }')).toEqual([])
})

test('mobile quick filing and row menu actions keep 44 px targets', async () => {
  const css = await Bun.file(new URL('./ds-app.css', import.meta.url)).text()
  expect(css).toContain('@media (max-width: 639px), (pointer: coarse) { .le-quick-actions .le-btn, .le-menu--mailrow .le-menu-item { min-width: var(--control-height-lg); min-height: var(--control-height-lg); } }')
})

test('the mobile quick-action exception rejects an unconditional height', () => {
  expect(offending(rule('.le-quick-actions .le-btn'))).toEqual(['.le-quick-actions .le-btn'])
})

test('grouping a mail row menu keeps its base width and wraps the hint', async () => {
  const css = await Bun.file(new URL('./ds-app.css', import.meta.url)).text()
  expect(css).toContain('.le-menu--grouped:not(.le-menu--mailrow) { width: 24rem; }')
  expect(css).toContain('.le-menu--mailrow .le-menu-group-label { overflow-wrap: anywhere; }')
})
