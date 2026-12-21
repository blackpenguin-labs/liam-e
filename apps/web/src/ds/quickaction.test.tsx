import { afterEach, expect, test } from 'bun:test'
import { cleanup, render } from '@testing-library/react'
import { QuickAction } from './QuickAction'

afterEach(cleanup)

test('a tile with and without a tip has the same wrapper structure and classes', () => {
  const shape = (tip?: string) => {
    const { container } = render(<QuickAction icon="clock" title="Titel" sub="Unterzeile" tip={tip} onClick={() => {}} />)
    const nodes = [...container.querySelectorAll('*:not(svg, svg *)')].map(node => `${node.tagName}.${node.getAttribute('class')}`)
    cleanup()
    return nodes
  }
  expect(shape()).toEqual(shape('Hinweis'))
  expect(shape()[0]).toBe('SPAN.le-tooltip-anchor')
})

test('the tile fills its anchor in every container, so a tip does not shrink it in a grid', async () => {
  const css = await Bun.file(new URL('../styles/ds.css', import.meta.url)).text()
  expect(css).toMatch(/^\.le-tooltip-anchor > \.le-qa \{ flex: 1; min-width: 0; \}$/mu)
  const appCss = await Bun.file(new URL('../styles/ds-app.css', import.meta.url)).text()
  expect(appCss).not.toContain('.le-chat-quick-actions > .le-tooltip-anchor > .le-qa')
})
