import { expect, test } from 'bun:test'
import { existsSync, readdirSync, readFileSync } from 'node:fs'
import { dirname, join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

// Settings pages link to the app or to the web, and carry no test or debug controls (DESIGN §9.7).
const source = fileURLToPath(new URL('..', import.meta.url))
const roots = ['settings', 'routes/_app/settings']

// The one link to a check: the owner's device check for speech (#228), required before speech can be switched on.
const exceptions: Record<string, string[]> = { 'settings/AudioSettings.tsx': ['deviceTest', 'deviceTestIntro', 'openDeviceTest', '/audio-device-test'] }

const testOrDebug = /(?:Test|Debug)(?:s|ing)?(?![a-z])|(?<![A-Za-z])(?:test|debug)(?:s|ing)?(?![a-z])|testid|TEST|DEBUG/
const otherScheme = /\b(?!https:)[a-z][a-z0-9+.-]*:\/\/|^\s*(?:mailto|tel|sms|javascript|data|file|intent|shortcuts|webcal):/i

function problems(code: string, file: string): string[] {
  const found: string[] = []
  const allowed = new Set(exceptions[file])
  const tree = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
  function check(text: string): void {
    if (allowed.has(text)) return
    if (otherScheme.test(text)) found.push(`${file}: link scheme in „${text}“`)
    if (testOrDebug.test(text)) found.push(`${file}: test or debug control in „${text}“`)
  }
  function visit(node: ts.Node): void {
    if (ts.isImportDeclaration(node)) return
    // A link written into the markup: any scheme but https is refused, whatever its name.
    if (ts.isJsxAttribute(node) && node.name.getText() === 'href' && node.initializer) {
      const value = ts.isJsxExpression(node.initializer) ? node.initializer.expression : node.initializer
      if (value && ts.isStringLiteralLike(value) && /^\s*(?!https:)[a-z][a-z0-9+.-]*:/i.test(value.text)) found.push(`${file}: link scheme in „${value.text}“`)
    }
    // `pattern.test(value)` is a regular expression, not a control.
    const patternCall = ts.isIdentifier(node) && node.text === 'test' && ts.isPropertyAccessExpression(node.parent) && node.parent.name === node && ts.isCallExpression(node.parent.parent)
    if (!patternCall && (ts.isIdentifier(node) || ts.isStringLiteralLike(node) || ts.isTemplateHead(node) || ts.isTemplateMiddle(node) || ts.isTemplateTail(node) || ts.isJsxText(node))) check(node.text)
    ts.forEachChild(node, visit)
  }
  visit(tree)
  return [...new Set(found)]
}

const own = [
  'routes/_app/settings.tsx',
  ...roots.flatMap((root) => readdirSync(join(source, root), { recursive: true, encoding: 'utf8' })
    .filter((name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name))
    .map((name) => relative(source, join(source, root, name)))),
]

/** The component files `file` imports, without the design system, and what those import in turn. */
function views(file: string, seen: Set<string>): Set<string> {
  if (seen.has(file)) return seen
  seen.add(file)
  for (const { fileName } of ts.preProcessFile(readFileSync(join(source, file), 'utf8')).importedFiles) {
    // Relative imports and the `@/` alias of tsconfig.json; anything else is a package.
    const alias = fileName.startsWith('@/')
    if (!alias && !fileName.startsWith('.')) continue
    const target = alias ? join(source, fileName.slice(2)) : join(source, dirname(file), fileName)
    const candidates = fileName.endsWith('.tsx') ? [target] : [`${target}.tsx`, join(target, 'index.tsx')]
    const found = candidates.find((candidate) => existsSync(candidate))
    if (!found) continue
    const view = relative(source, found)
    if (!view.startsWith('ds/')) views(view, seen)
  }
  return seen
}

// A settings view may live anywhere: the scan follows what the settings files import.
const files = [...own.reduce((seen, file) => views(file, seen), new Set<string>())]

test('settings pages hold no other link schemes and no test or debug controls', () => {
  expect(files).toContain('settings/AudioSettings.tsx')
  expect(files).toContain('routes/_app/settings/controls/index.tsx')
  for (const view of ['prompts/Settings.tsx', 'prompts/Library.tsx', 'prompts/Editor.tsx', 'calendar/CalendarSources.tsx']) expect(files).toContain(view)
  expect(files.flatMap((file) => problems(readFileSync(join(source, file), 'utf8'), file))).toEqual([])
})

test('the settings source rules reject app links and test controls', () => {
  for (const code of [
    '<a href="shortcuts://run-shortcut?name=x">Start</a>',
    "<a href={'shortcuts:run'}>Start</a>",
    'const url = `obsidian://open?vault=${vault}`',
    '<button data-testid="x">Start</button>',
    'const debugPanel = <p>Debug</p>',
    '<button onClick={runShortcutsTest}>Start</button>',
    '<a href="/audio-device-test">Start</a>',
  ]) expect(problems(code, 'settings/Example.tsx')).not.toEqual([])
  expect(problems('const ok = /x/.test(latest) && <a href="https://example.org/help">Help</a>', 'settings/Example.tsx')).toEqual([])
})
