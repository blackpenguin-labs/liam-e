// i18n-exempt: reads the design document for tests.
import { readFileSync } from 'node:fs'

/** The body rows of the table under the `#### <title>` heading in DESIGN.md, without code ticks. */
export function designTable(title: string): string[][] {
  const design = readFileSync(new URL('../../../../DESIGN.md', import.meta.url), 'utf8')
  const heading = `\n#### ${title}\n`
  const start = design.indexOf(heading)
  if (start < 0) throw new Error(`DESIGN.md has no table „${title}“`)
  const lines = design.slice(start + heading.length).split('\n')
  const first = lines.findIndex(line => line.startsWith('|'))
  const rows: string[][] = []
  for (const line of lines.slice(first)) {
    if (!line.startsWith('|')) break
    rows.push(line.slice(1, -1).split('|').map(cell => cell.trim().replace(/^`(.*)`$/u, '$1')))
  }
  return rows.slice(2)
}
