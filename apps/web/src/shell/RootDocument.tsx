import { HeadContent, Scripts } from '@tanstack/react-router'
import { useEffect, type ReactNode } from 'react'
import { initAudioSession } from '../audio/session'
import { registerServiceWorker } from '../pwa/register'
import { useRootTexts } from '../root-screens'
import { themeScript, useThemeSync } from './theme'

/**
 * The HTML document. Layout belongs in a layout route, not here: wrap pages in a pathless
 * `routes/_<name>.tsx` so a page can opt out of it by living outside that directory.
 *
 * It renders in the root screens' language and direction (`root-screens.tsx`), so the server's
 * document already says which language it is in. `suppressHydrationWarning` covers attributes a
 * script sets on `<html>` before React hydrates, such as the theme class.
 *
 * This lives in `shell/` rather than in `routes/__root.tsx` because the root route imports
 * Vite-only modules (`?worker&url`, `?url`, `import.meta.glob`), which bun's test runner cannot
 * load; the document and its startup effects are exercised by tests here. `routes/__root.tsx`
 * renders this component as its `shellComponent` and passes the service worker URL in.
 */
export function RootDocument({ children, serviceWorkerUrl }: { children: ReactNode; serviceWorkerUrl?: string }) {
  const { lang, dir } = useRootTexts()
  useThemeSync()
  useEffect(() => {
    // Before any audio code runs: a Home Screen web app must not interrupt other apps' audio at
    // launch; only an explicit audio action takes the session (audio/session.ts).
    initAudioSession()
  }, [])
  useEffect(() => {
    if (!import.meta.env.PROD || !serviceWorkerUrl) return
    return registerServiceWorker(serviceWorkerUrl)
  }, [serviceWorkerUrl])

  return (
    <html lang={lang} dir={dir} suppressHydrationWarning>
      <head>
        {/* Sets a stored theme on <html> before the first paint (see shell/theme.ts). */}
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
        <HeadContent />
      </head>
      <body>
        {children}
        <Scripts />
      </body>
    </html>
  )
}
