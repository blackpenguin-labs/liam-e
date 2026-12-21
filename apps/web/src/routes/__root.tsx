import type { QueryClient } from "@tanstack/react-query";
import { createRootRouteWithContext } from "@tanstack/react-router";
import type { ReactNode } from "react";

import { DEFAULT_APP_NAME } from "../app-name";
import { plainRootScreens, type RootScreens } from "../root-screens";
import { RootDocument } from "../shell/RootDocument";

export interface RouterContext {
  queryClient: QueryClient;
  /** Where `/` sends the user; see `landing.ts`. */
  landingPath: () => string | undefined;
  /** The app's display name; see `app-name.ts`. Absent only in a test's hand-built router. */
  appName?: string;
  /**
   * The contributed root screens; see `root-screens-source.ts`. `router.tsx` provides them; absent
   * only in a test's hand-built router, which falls back to the plain English screens.
   */
  rootScreens?: RootScreens;
}

/**
 * The root route's document shell. The document itself lives in `shell/RootDocument.tsx`.
 *
 * This module deliberately loads without Vite (bun's test runner imports it to render the shell):
 * the Vite-only URLs — the service worker's (`?worker&url`) and the stylesheet's (`?url`) — are
 * imported lazily where they are used, never at module load, and the contributed root screens
 * arrive through the router context instead of `root-screens-source.ts` (`import.meta.glob`).
 */
const shellComponent = ({ children }: { children: ReactNode }) => (
  <RootDocument>{children}</RootDocument>
);

export const Route = createRootRouteWithContext<RouterContext>()({
  // The initial language can vary between requests to the same URL.
  headers: () => ({ Vary: "Accept-Language, Cookie", "Cache-Control": "private, no-cache" }),
  beforeLoad: ({ context }) => ({
    locale: (context.rootScreens ?? plainRootScreens).resolveLocale(),
  }),
  head: async ({ match }) => {
    const appName = match.context.appName ?? DEFAULT_APP_NAME;
    // The bundled stylesheet's URL, imported lazily so this module also loads where Vite's `?url`
    // imports do not exist (bun's test runner); `head` only runs inside the router, never at import
    // time. Without the URL the page keeps its default look rather than losing the whole head.
    let appCss: string | undefined;
    try {
      appCss = (await import("../index.css?url")).default;
    } catch {
      appCss = undefined;
    }
    return {
      meta: [
        { charSet: "utf-8" },
        { name: "viewport", content: "width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content" },
        { name: "theme-color", content: "#0e6b5e" },
        { name: "mobile-web-app-capable", content: "yes" },
        { name: "apple-mobile-web-app-capable", content: "yes" },
        { name: "apple-mobile-web-app-title", content: appName },
        { title: appName },
      ],
      links: [
        ...(appCss === undefined ? [] : [{ rel: "stylesheet", href: appCss }]),
        { rel: "icon", type: "image/svg+xml", href: "/favicon.svg" },
        { rel: "manifest", href: "/manifest.webmanifest", crossOrigin: "use-credentials" },
        { rel: "apple-touch-icon", sizes: "180x180", href: "/app-180.png" },
      ],
    };
  },
  shellComponent,
});
