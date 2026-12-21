import type { QueryClient } from "@tanstack/react-query";
import { createRootRouteWithContext } from "@tanstack/react-router";
import type { ReactNode } from "react";
import serviceWorkerUrl from "../pwa/service-worker.ts?worker&url";

import { DEFAULT_APP_NAME } from "../app-name";
import { contributedRootScreens } from "../root-screens-source";
import { RootDocument } from "../shell/RootDocument";

import appCss from "../index.css?url";

export interface RouterContext {
  queryClient: QueryClient;
  /** Where `/` sends the user; see `landing.ts`. */
  landingPath: () => string | undefined;
  /** The app's display name; see `app-name.ts`. Absent only in a test's hand-built router. */
  appName?: string;
}

/**
 * The root route's document shell. The document itself lives in `shell/RootDocument.tsx` because
 * this module imports Vite-only modules (`?worker&url`, `?url`, `import.meta.glob`), which bun's
 * test runner cannot load; tests render the document from its own module.
 */
const shellComponent = ({ children }: { children: ReactNode }) => (
  <RootDocument serviceWorkerUrl={serviceWorkerUrl}>{children}</RootDocument>
);

export const Route = createRootRouteWithContext<RouterContext>()({
  // The initial language can vary between requests to the same URL.
  headers: () => ({ Vary: "Accept-Language, Cookie", "Cache-Control": "private, no-cache" }),
  beforeLoad: () => ({ locale: contributedRootScreens.resolveLocale() }),
  head: ({ match }) => {
    const appName = match.context.appName ?? DEFAULT_APP_NAME;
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
        { rel: "stylesheet", href: appCss },
        { rel: "icon", type: "image/svg+xml", href: "/favicon.svg" },
        { rel: "manifest", href: "/manifest.webmanifest", crossOrigin: "use-credentials" },
        { rel: "apple-touch-icon", sizes: "180x180", href: "/app-180.png" },
      ],
    };
  },
  shellComponent,
});
