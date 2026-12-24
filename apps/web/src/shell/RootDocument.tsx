import { HeadContent, Scripts } from '@tanstack/react-router'
import { useEffect, type ReactNode } from 'react'
import { initAudioSession } from '../audio/session'
import { registerServiceWorker } from '../pwa/register'
import { OpenTargetPrompt } from '../pwa/OpenTargetPrompt'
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
 * This lives in `shell/` rather than in `routes/__root.tsx` so the document and its startup
 * effects are exercised by tests directly; `routes/__root.tsx` renders this component as its
 * `shellComponent`. Like that route, this module loads without Vite (bun's test runner): the service
 * worker's bundled URL (`?worker&url`) is imported lazily inside the production-only effect below.
 */
export function RootDocument({ children }: { children: ReactNode }) {
  const { lang, dir } = useRootTexts()
  useThemeSync()
  useEffect(() => {
    // Before any audio code runs: a Home Screen web app must not interrupt other apps' audio at
    // launch; only an explicit audio action takes the session (audio/session.ts).
    initAudioSession()
  }, [])
  useEffect(() => {
    if (!import.meta.env.PROD) return
    let dispose: (() => void) | undefined
    let cancelled = false
    const register = async () => {
      try {
        // Lazy: Vite's `?worker&url` import does not exist where this module loads without Vite
        // (bun's test runner), and this effect only runs in the production build anyway.
        const worker = await import('../pwa/service-worker.ts?worker&url')
        if (!cancelled) dispose = registerServiceWorker(worker.default)
      } catch {
        // The URL chunk failed to load; the online app keeps working without the offline worker.
      }
    }
    void register()
    return () => {
      cancelled = true
      dispose?.()
    }
  }, [])

  return (
    <html lang={lang} dir={dir} suppressHydrationWarning>
      <head>
        {/* Sets a stored theme on <html> before the first paint (see shell/theme.ts). */}
        <script dangerouslySetInnerHTML={{ __html: themeScript }} />
        <HeadContent />
      </head>
      <body>
        {children}
        {/* A click on a notification never moves this window on its own: it asks first, and the
            owner's choice goes through the router instead of reloading the document. */}
        <OpenTargetPrompt />
        <Scripts />
      </body>
    </html>
  )
}
