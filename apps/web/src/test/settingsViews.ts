import { readdirSync, readFileSync } from 'node:fs'
import { join, relative } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

// The sources the settings guards scan. Paths are relative to `source`.
export const source = fileURLToPath(new URL('..', import.meta.url))

/** A `.ts` module that passes something on: `export … from`, `export { X }` or `export default X`. */
function reExports(code: string): boolean {
  return ts.createSourceFile('barrel.ts', code, ts.ScriptTarget.Latest).statements.some(
    (statement) => ts.isExportDeclaration(statement) || (ts.isExportAssignment(statement) && ts.isIdentifier(statement.expression)),
  )
}

/**
 * The `own` files and the component files they reach, without the design system.
 * Imports of components are followed, also through `.ts` barrels; a barrel outside `own` is not a view itself.
 */
export function reachableViews(root: string, own: string[]): string[] {
  const views = new Set<string>()
  const seen = new Set<string>()
  // TypeScript's own resolution, set up as in tsconfig.json, so a `.js` specifier finds its `.ts` or `.tsx` source.
  const options: ts.CompilerOptions = {
    moduleResolution: ts.ModuleResolutionKind.Bundler,
    allowImportingTsExtensions: true,
    jsx: ts.JsxEmit.ReactJSX,
    paths: { '@/*': [join(root, '*')] },
  }
  function visit(file: string): void {
    if (seen.has(file)) return
    seen.add(file)
    const code = readFileSync(join(root, file), 'utf8')
    const view = file.endsWith('.tsx') || own.includes(file)
    if (view) views.add(file)
    else if (!reExports(code)) return
    for (const { fileName } of ts.preProcessFile(code).importedFiles) {
      // Relative imports and the `@/` alias of tsconfig.json; anything else is a package.
      if (!fileName.startsWith('@/') && !fileName.startsWith('.')) continue
      const found = ts.resolveModuleName(fileName, join(root, file), options, ts.sys).resolvedModule?.resolvedFileName
      // Styles, assets and declaration files hold no view.
      if (!found || !/(?<!\.d)\.tsx?$/.test(found)) continue
      const next = relative(root, found)
      if (!next.startsWith('ds/')) visit(next)
    }
  }
  own.forEach(visit)
  return [...views]
}

/** Every settings view. One may live anywhere: the scan follows what the settings files import. */
export function settingsViews(): string[] {
  return reachableViews(source, [
    'routes/_app/settings.tsx',
    ...['settings', 'routes/_app/settings'].flatMap((root) => readdirSync(join(source, root), { recursive: true, encoding: 'utf8' })
      .filter((name) => /\.tsx?$/.test(name) && !/\.test\.tsx?$/.test(name))
      .map((name) => join(root, name))),
  ])
}
