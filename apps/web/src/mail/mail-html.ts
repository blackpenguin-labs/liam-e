import createDOMPurify from 'dompurify'

type RGB = [number, number, number]
const darkSurface: RGB = [34, 45, 43]
const darkInk: RGB = [232, 239, 236]
const lightInk: RGB = [27, 36, 34]
const linkInk: RGB = [122, 211, 195]

function rgb(value: string): RGB | null {
  const names: Record<string, string> = { white: '#ffffff', black: '#000000', transparent: '', red: '#ff0000', blue: '#0000ff', gray: '#808080', grey: '#808080' }
  value = value.trim().toLowerCase()
  value = names[value] ?? value
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/u.exec(value)?.[1]
  if (hex) {
    const full = hex.length === 3 ? [...hex].map(x => x + x).join('') : hex
    return [0, 2, 4].map(i => Number.parseInt(full.slice(i, i + 2), 16)) as RGB
  }
  const match = /^rgb\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*\)$/u.exec(value)
  if (!match) return null
  const result = match.slice(1).map(Number)
  return result.every(n => n <= 255) ? result as RGB : null
}

function luminance(color: RGB): number {
  const linear = color.map(n => { const v = n / 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 })
  return 0.2126 * linear[0]! + 0.7152 * linear[1]! + 0.0722 * linear[2]!
}

function contrast(a: RGB, b: RGB): number {
  const values = [luminance(a), luminance(b)].sort((x, y) => x - y)
  return (values[1]! + 0.05) / (values[0]! + 0.05)
}

const hexColor = (value: RGB) => `#${value.map(n => n.toString(16).padStart(2, '0')).join('')}`
function readableInk(background: RGB): RGB {
  const preferred = contrast(background, darkInk) >= contrast(background, lightInk) ? darkInk : lightInk
  if (contrast(background, preferred) >= 4.5) return preferred
  const white: RGB = [255, 255, 255], black: RGB = [0, 0, 0]
  return contrast(background, white) >= contrast(background, black) ? white : black
}

// Visit each character once, discarding incomplete blocks. Callers bound both input and output.
function blocks(input: string, limit: number): Array<[string, string]> {
  const result: Array<[string, string]> = []
  let start = 0, open = -1, depth = 0
  for (let i = 0; i < input.length && result.length < limit; i++) {
    if (input[i] === ';' && depth === 0) {
      start = i + 1
    } else if (input[i] === '{') {
      if (depth === 0) open = i
      depth++
    } else if (input[i] === '}' && depth > 0) {
      depth--
      if (depth === 0 && open >= 0) {
        result.push([input.slice(start, open).trim(), input.slice(open + 1, i)])
        start = i + 1
      }
    }
  }
  return result
}

// CSS comments and legacy HTML comment delimiters are discarded in one pass.
// URL-bearing declarations are still excluded from the rules subsequently accepted.
function stripComments(input: string): string {
  const output: string[] = []
  let i = 0, quote = ''
  while (i < input.length) {
    const c = input[i]!
    if (quote) {
      output.push(c)
      if (c === '\\' && i + 1 < input.length) output.push(input[++i]!)
      else if (c === quote) quote = ''
      i++
    } else if (c === '"' || c === "'") {
      quote = c
      output.push(c)
      i++
    } else if (input.startsWith('/*', i)) {
      const end = input.indexOf('*/', i + 2)
      if (end < 0) break
      output.push(' ')
      i = end + 2
    } else if (input.startsWith('<!--', i)) {
      output.push(' ')
      i += 4
    } else if (input.startsWith('-->', i)) {
      output.push(' ')
      i += 3
    } else {
      output.push(c)
      i++
    }
  }
  return output.join('')
}

// Only simple selectors and literal colour declarations survive; arbitrary sender CSS
// never reaches the frame. In particular URL-bearing declarations and at-rules are dropped.
type DarkRule = { selector: string; declarations: Array<[string, string]> }
function darkRules(stylesheets: string[]): DarkRule[] {
  const rules: DarkRule[] = []
  for (const style of stylesheets) {
    for (const [header, media] of blocks(stripComments(style), 128)) {
      if (!/^@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)$/iu.test(header)) continue
      for (const [selector, body] of blocks(media, 128 - rules.length)) {
        if (!/^[a-z0-9_.*#\-,\s>]+$/iu.test(selector)) continue
        const declarations: Array<[string, string]> = body.split(';').flatMap(declaration => {
          const colon = declaration.indexOf(':')
          if (colon < 0) return []
          const name = declaration.slice(0, colon).trim().toLowerCase()
          if (!['color', 'background', 'background-color'].includes(name)) return []
          let value = declaration.slice(colon + 1).trim()
          if (value.toLowerCase().endsWith('!important')) value = value.slice(0, -10).trim()
          if (!rgb(value)) return []
          return [[name === 'background' ? 'background-color' : name, value]]
        })
        if (declarations.length) rules.push({ selector, declarations })
      }
    }
  }
  return rules
}

function applyDarkRules(fragment: DocumentFragment, rules: DarkRule[]): void {
  const matched = new WeakMap<Element, Map<string, { value: string; weight: number }>>()
  const explicitBackground = new WeakSet<Element>()
  let selectorBudget = 128
  for (const rule of rules) {
    if (rule.selector.length > 512) continue
    for (const selector of rule.selector.split(',')) {
      if (selectorBudget-- <= 0) break
      const part = selector.trim()
        .replace(/(^|[\s>])html\s*(?:>\s*)?body(?=$|[.#\s>])/giu, '$1body')
        .replace(/(^|[\s>])(html|body)(?=$|[.#\s>])/giu, '$1.le-mail-dark-root')
      const weight = (part.match(/#[\w-]+/gu)?.length ?? 0) * 1_000_000
        + (part.match(/\.[\w-]+/gu)?.length ?? 0) * 1_000
        + (part.match(/(?:^|[\s>])([a-z][\w-]*)/giu)?.length ?? 0)
      let elements: NodeListOf<Element>
      try { elements = fragment.querySelectorAll(part) } catch { continue }
      for (const node of elements) {
        const values = matched.get(node) ?? new Map<string, { value: string; weight: number }>()
        for (const [name, value] of rule.declarations) {
          const previous = values.get(name)
          if (!previous || weight >= previous.weight) values.set(name, { value, weight })
        }
        matched.set(node, values)
      }
    }
  }
  const backgrounds = new WeakMap<Node, RGB>(), foregrounds = new WeakMap<Node, RGB>()
  for (const node of fragment.querySelectorAll('*')) {
    if (!(node instanceof window.HTMLElement)) continue
    const values = matched.get(node)
    for (const [name, selected] of values ?? []) {
      node.style.setProperty(name, selected.value)
      if (name === 'background-color') explicitBackground.add(node)
    }
    const parent = node.parentNode ? backgrounds.get(node.parentNode) : undefined
    const backgroundValue = node.style.backgroundColor
    const background = rgb(backgroundValue) ?? (backgroundValue && backgroundValue !== 'transparent' ? darkSurface : null)
    const effective = background ? (!explicitBackground.has(node) && luminance(background) > 0.35 ? darkSurface : background) : (parent ?? darkSurface)
    backgrounds.set(node, effective)
    if (background && !explicitBackground.has(node) && (luminance(background) > 0.35 || !rgb(backgroundValue))) node.style.backgroundColor = hexColor(effective)
    const foreground = rgb(node.style.color) ?? (node.nodeName === 'A' ? linkInk : (node.parentNode ? foregrounds.get(node.parentNode) : undefined)) ?? darkInk
    const readable = contrast(foreground, effective) >= 4.5 ? foreground : readableInk(effective)
    foregrounds.set(node, readable)
    if (node.nodeName === 'A' || readable !== foreground || (node.style.color && !rgb(node.style.color))) node.style.color = hexColor(readable)
  }
}

// Inline properties that only affect layout and typography inside the frame. Positioning
// stays out, and values that could load anything are rejected below.
const styleNames = new Set([
  'color', 'background', 'background-color', 'font', 'font-family', 'font-weight', 'font-style', 'font-size', 'line-height', 'letter-spacing',
  'text-align', 'text-decoration', 'text-transform', 'white-space', 'vertical-align', 'list-style-type',
  'display', 'visibility', 'opacity', 'overflow', 'width', 'min-width', 'max-width', 'height', 'max-height',
  'padding', 'padding-top', 'padding-right', 'padding-bottom', 'padding-left',
  'margin', 'margin-top', 'margin-right', 'margin-bottom', 'margin-left',
  'border', 'border-top', 'border-right', 'border-bottom', 'border-left', 'border-color', 'border-width', 'border-style',
  'border-radius', 'border-collapse', 'border-spacing', 'table-layout',
])

// Splits off a trailing `!important`. Deliberately without a regular expression: mail is
// untrusted and a backtracking pattern over long whitespace would freeze the tab.
function splitPriority(input: string): { value: string; important: string } {
  const trimmed = input.trim()
  const bang = trimmed.lastIndexOf('!')
  if (bang < 0 || trimmed.slice(bang + 1).trim().toLowerCase() !== 'important') return { value: trimmed, important: '' }
  return { value: trimmed.slice(0, bang).trim(), important: '!important' }
}

function safeStyle(input: string): string {
  return input.split(';').flatMap(part => {
    const pieces = part.split(':')
    if (pieces.length !== 2) return []
    const property = pieces[0]!.trim().toLowerCase()
    const { value, important } = splitPriority(pieces[1]!)
    if (!styleNames.has(property) || !value) return []
    if (!(property.startsWith('font') ? /^[#\w\s.,%()\-/'"]+$/u : /^[#\w\s.,%()\-]+$/u).test(value)) return []
    if (/(url|expression|var|image|import)\s*\(|@import/iu.test(value)) return []
    return [`${property}:${value}${important}`]
  }).join(';')
}

// Mail is mostly laid out about 600 px wide. A fixed width above this shrinks with the view.
const FLEXIBLE_FROM = 320

const pixels = (value: string | null | undefined) => {
  const match = /^(\d+(?:\.\d+)?)\s*(?:px)?$/iu.exec(splitPriority(value ?? '').value)
  return match ? Number(match[1]) : 0
}

type Declaration = { value: string; important: string }

const fallbackColors = new Set(['white', 'black', 'red', 'blue', 'gray', 'grey'])
const nonSolidColors = new Set(['transparent', 'currentcolor', 'inherit', 'initial', 'unset', 'revert', 'revert-layer'])

function supportsDeclaration(property: string, value: string): boolean {
  return typeof window.CSS?.supports === 'function' ? window.CSS.supports(property, value) : true
}

function supportsColor(value: string): boolean {
  if (typeof window.CSS?.supports === 'function') return window.CSS.supports('color', value)
  return fallbackColors.has(value.toLowerCase()) || /^rgba?\([^()]*\)$/iu.test(value)
}

function isOpaque(token: string): boolean {
  if (token.startsWith('#')) {
    if (token.length === 5) return token[4]!.toLowerCase() === 'f'
    if (token.length === 9) return token.slice(7).toLowerCase() === 'ff'
    return true
  }
  const open = token.indexOf('(')
  if (open < 0 || !token.endsWith(')')) return true
  const color = token.slice(open + 1, -1)
  let alpha: string | undefined
  if (color.includes('/')) {
    const parts = color.split('/')
    if (parts.length !== 2) return false
    alpha = parts[1]!.trim()
  } else {
    const parts = color.split(',')
    if (parts.length === 4) alpha = parts[3]!.trim()
  }
  if (alpha === undefined) return true
  if (alpha.endsWith('%')) {
    const percent = Number.parseFloat(alpha)
    return Number.isFinite(percent) && percent >= 100
  }
  const value = Number.parseFloat(alpha)
  return Number.isFinite(value) && value === 1
}

// A gradient would paint over the colour the contrast pass of the dark appearance reads, so it
// is reduced to its first solid literal colour.
function gradientColor(background: string): string | null {
  const tokenPattern = /#[0-9a-f]{3,8}(?![0-9a-f-])|(?:rgba?|hsla?|hwb|oklch|oklab|lch|lab|color)\([^()]*\)|[a-z0-9-]+/giu
  let checked = 0
  for (const match of background.matchAll(tokenPattern)) {
    const token = match[0]
    if (token.startsWith('#')) {
      if (/^#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})$/iu.test(token) && isOpaque(token)) return token
      continue
    }
    if (token.includes('(')) {
      if (checked++ < 64 && supportsColor(token) && isOpaque(token)) return token
      continue
    }
    // CSS named colours are 3–20 ASCII letters with no digits or hyphens.
    if (token.length < 3 || token.length > 20 || !/^[a-z]+$/iu.test(token)) continue
    const lower = token.toLowerCase()
    if (nonSolidColors.has(lower)) continue
    if (checked++ < 64 && supportsColor(lower)) return token
  }
  return null
}

function setDeclaration(declarations: Map<string, Declaration>, property: string, value: string, important = ''): boolean {
  const existing = declarations.get(property)
  if (existing?.important && !important) return false
  declarations.delete(property)
  declarations.set(property, { value, important })
  return true
}

// Resolves repeated declarations like CSS: invalid values are ignored, `!important` beats a
// later normal declaration, and gradients fall back to an earlier solid background if they
// contain no usable colour.
function parseDeclarations(style: string): Map<string, Declaration> {
  const declarations = new Map<string, Declaration>()
  for (const part of style.split(';')) {
    const colon = part.indexOf(':')
    if (colon <= 0) continue
    const property = part.slice(0, colon)
    const { value, important } = splitPriority(part.slice(colon + 1))
    if (!value || !supportsDeclaration(property, value)) continue
    if (property === 'background' && value.toLowerCase().includes('gradient(')) {
      const colour = gradientColor(value)
      if (!colour) continue
      const existingBg = declarations.get('background')
      if (existingBg?.important && !important) continue
      if (setDeclaration(declarations, 'background-color', colour, important)) declarations.delete('background')
      continue
    }
    if (setDeclaration(declarations, property, value, important) && property === 'background') {
      const existingColor = declarations.get('background-color')
      if (existingColor && (!existingColor.important || important)) declarations.delete('background-color')
    }
  }
  return declarations
}

const nonWrappingWhiteSpace = (value: string) => /\bnowrap\b|^pre$/iu.test(value)

// Turns legacy colour attributes into inline styles (so dark appearance sees them), fixed
// layout widths into maximum widths (so a phone does not cut the message off), and relaxes
// non-wrapping whitespace around long unbroken references so they can wrap inside 390 px.
function adaptPresentation(fragment: DocumentFragment): void {
  const elements = [...fragment.querySelectorAll('*')]
  const hasLongText = new WeakSet<Element>()
  for (let i = elements.length - 1; i >= 0; i--) {
    const node = elements[i]!
    const declarations = parseDeclarations(node.getAttribute('style') ?? '')
    for (const [attribute, property] of [['bgcolor', 'background-color'], ['color', 'color']] as const) {
      const value = node.getAttribute(attribute)?.trim()
      node.removeAttribute(attribute)
      if (!value || declarations.has(property) || (property === 'background-color' && declarations.has('background'))) continue
      const normalized = /^#?[0-9a-f]{6}$/iu.test(value) ? `#${value.replace('#', '')}` : (/^(?:#[0-9a-f]{3}|[a-z]+)$/iu.test(value) ? value : '')
      if (normalized && supportsDeclaration(property, normalized)) declarations.set(property, { value: normalized, important: '' })
    }
    // A declared width wins over the attribute, and a tighter cap set by the sender stays.
    const attributeWidth = pixels(node.getAttribute('width'))
    const declared = declarations.get('width')
    const width = declared === undefined ? attributeWidth : pixels(declared.value)
    if (pixels(declarations.get('min-width')?.value) > FLEXIBLE_FROM) declarations.delete('min-width')
    if (attributeWidth > FLEXIBLE_FROM) node.removeAttribute('width')
    if (width > FLEXIBLE_FROM) {
      node.removeAttribute('width')
      declarations.set('width', { value: '100%', important: '' })
      const cap = declarations.get('max-width')
      const capPixels = pixels(cap?.value)
      if (cap === undefined || cap.value === '100%' || capPixels > width) declarations.set('max-width', { value: `${width}px`, important: '' })
      if (node.nodeName === 'IMG') {
        node.removeAttribute('height')
        declarations.delete('height')
      }
    }
    // Long unbroken text (a plain URL) may break anywhere, so it cannot widen a table. Other
    // cells keep their words whole.
    const directLongText = [...node.childNodes].some(child => child.nodeType === 3 && /\S{25}/u.test(child.textContent ?? ''))
    if (directLongText) declarations.set('overflow-wrap', { value: 'anywhere', important: '' })
    if (directLongText || hasLongText.has(node)) {
      if (node.parentElement) hasLongText.add(node.parentElement)
      const whiteSpace = declarations.get('white-space')?.value
      if (whiteSpace && nonWrappingWhiteSpace(whiteSpace)) {
        if (node.nodeName === 'PRE' || /^pre$/iu.test(whiteSpace)) declarations.set('white-space', { value: 'pre-wrap', important: '' })
        else declarations.delete('white-space')
      } else if (node.nodeName === 'PRE' && !whiteSpace) {
        declarations.set('white-space', { value: 'pre-wrap', important: '' })
      }
    }
    const style = [...declarations].map(([name, { value, important }]) => `${name}:${value}${important}`).join(';')
    if (style) node.setAttribute('style', style)
    else node.removeAttribute('style')
  }
}

// The DOM is detached and never inserted into the app; the result is only used inside
// an opaque-origin, scriptless sandbox with its own restrictive CSP.
export function prepareMailDocument(raw: string, images: boolean, placeholder: string, dark = false): { document: string; hasRemoteImages: boolean } {
  const purifier = createDOMPurify(window)
  let hasRemoteImages = false
  const stylesheets: string[] = []
  let cssBudget = 50_000
  if (dark) {
    // The detached sanitized fragment contains no image, frame, or link elements. Extract
    // actual style nodes, never matches from comments or attribute strings.
    const fragment = createDOMPurify(window).sanitize(raw.slice(0, 200_000), {
      ALLOWED_TAGS: ['style'], ALLOWED_ATTR: [], FORCE_BODY: true,
      RETURN_DOM_FRAGMENT: true, SAFE_FOR_XML: false,
    })
    // DOMPurify 3.5.1 types the fragment as nullable; no fragment means no stylesheets.
    for (const node of fragment?.querySelectorAll('style') ?? []) {
      if (cssBudget <= 0 || stylesheets.length >= 32) break
      const css = (node.textContent ?? '').slice(0, cssBudget)
      stylesheets.push(css)
      cssBudget -= css.length
    }
  }
  purifier.addHook('uponSanitizeAttribute', (node, data) => {
    const name = data.attrName.toLowerCase()
    if (name === 'style') {
      data.attrValue = safeStyle(data.attrValue)
      if (!data.attrValue) data.keepAttr = false
    }
    if (name === 'href' || name === 'src') {
      try {
        const url = new URL(data.attrValue)
        if (name === 'src' && node.nodeName === 'IMG' && ['http:', 'https:'].includes(url.protocol)) hasRemoteImages = true
        if (!['http:', 'https:'].includes(url.protocol) || (name === 'src' && (!images || node.nodeName !== 'IMG'))) data.keepAttr = false
      } catch { data.keepAttr = false }
    }
  })
  purifier.addHook('afterSanitizeAttributes', node => {
    if (node.nodeName === 'A' && node.hasAttribute('href')) {
      node.setAttribute('target', '_blank')
      node.setAttribute('rel', 'noopener noreferrer')
    }
    if (node.nodeName === 'IMG' && !node.hasAttribute('src')) node.setAttribute('alt', placeholder)
  })
  const clean = purifier.sanitize(raw, {
    ALLOWED_TAGS: ['a', 'p', 'div', 'span', 'br', 'hr', 'b', 'strong', 'i', 'em', 'u', 's', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'blockquote', 'pre', 'code', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'img', 'center', 'font', 'small', 'big', 'sub', 'sup', 'strike', 'ins', 'del', 'caption', 'colgroup', 'col', 'article', 'section', 'header', 'footer', 'dl', 'dt', 'dd', 'address', 'figure', 'figcaption'],
    ALLOWED_ATTR: ['href', 'src', 'alt', 'title', 'width', 'height', 'colspan', 'rowspan', 'style', 'target', 'rel', 'class', 'id', 'align', 'valign', 'bgcolor', 'cellpadding', 'cellspacing', 'border', 'color', 'face', 'size', 'dir'],
    ALLOW_DATA_ATTR: false,
    RETURN_DOM_FRAGMENT: true,
  }) ?? window.document.createDocumentFragment() // no fragment renders nothing, never the raw HTML
  adaptPresentation(clean)
  let canvasBackground: RGB | null = null
  if (dark) {
    const root = clean.ownerDocument.createElement('div')
    root.className = 'le-mail-dark-root'
    root.append(clean)
    clean.append(root)
    applyDarkRules(clean, darkRules(stylesheets))
    canvasBackground = rgb(root.style.backgroundColor)
  }
  const wrapper = clean.ownerDocument.createElement('template')
  wrapper.content.append(clean)
  const content = wrapper.innerHTML
  const imagePolicy = images ? 'https: http:' : "'none'"
  const colors = dark ? `color-scheme:dark;background:${canvasBackground ? hexColor(canvasBackground) : '#161e1c'};color:#e8efec` : 'color-scheme:light;background:#fff;color:#171b1a'
  return { document: `<!doctype html><html><head><meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src ${imagePolicy}; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-src 'none'; object-src 'none'"><meta name="referrer" content="no-referrer"><style>html,body{margin:0;${colors};overflow-wrap:break-word}body{padding:8px;font:16px/1.5 sans-serif}a{overflow-wrap:anywhere}img{max-width:100%;height:auto}table{max-width:100%}</style></head><body>${content}</body></html>`, hasRemoteImages }
}

export function buildMailDocument(raw: string, images: boolean, placeholder: string): string {
  return prepareMailDocument(raw, images, placeholder).document
}
