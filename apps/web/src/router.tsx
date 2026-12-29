import { QueryClientProvider } from "@tanstack/react-query";
import { createRouter, useMatches } from "@tanstack/react-router";

import { installCallerIdentity } from "./api/callerIdentity";
import { client } from "./api/generated/client.gen";
import { createQueryClient } from "./api/queryClient";

import { AppLocale } from "./i18n/AppLocale";
import { resolveInitialLocales } from "./i18n/initial-locale";
import { resolveAppName } from "./app-name";
import { landingPath } from "./landing";
import { landingFallbacks } from "./landing-fallbacks";
import { NotFound } from "./not-found";
import { RootScreensContext } from "./root-screens";
import { contributedRootScreens } from "./root-screens-source";
import { RouteError } from "./route-error";
import type { RouterContext } from "./routes/__root";
import { routeTree } from "./routeTree.gen";
import { scrollRestorationOptions } from "./scroll-root";

// Called once per request on the server and once in the browser, so each gets its own cache.
export const getRouter = () => {
  // The tab's caller pass and the identity pause (#229).
  installCallerIdentity(client);
  const queryClient = createQueryClient();

  let initialLocales = resolveInitialLocales();
  const context: RouterContext = {
    queryClient,
    landingPath: (): string | undefined =>
      // oxlint-disable-next-line no-use-before-define -- called only once the router exists, to pick where `/` goes
      landingPath(router, landingFallbacks),
    appName: resolveAppName(),
    // The root route's `beforeLoad` reads the locale from here, so `routes/__root.tsx` itself
    // never imports `root-screens-source.ts` (`import.meta.glob` is Vite-only) and stays loadable
    // without Vite.
    rootScreens: contributedRootScreens,
  };

  const router = createRouter({
    routeTree,
    context,
    // The server resolves the app's name at request time; the browser adopts it before it matches
    // a route, so the first client render shows the name the server rendered.
    dehydrate: () => ({ appName: context.appName, initialLocales }),
    hydrate: (dehydrated) => {
      context.appName = dehydrated.appName;
      initialLocales = dehydrated.initialLocales;
    },
    ...scrollRestorationOptions,
    defaultErrorComponent: RouteError,
    defaultNotFoundComponent: NotFound,
    Wrap: ({ children }) => (
      <QueryClientProvider client={queryClient}>
        <RootScreensContext value={contributedRootScreens}>{children}</RootScreensContext>
      </QueryClientProvider>
    ),
    InnerWrap: ({ children }) => {
      const readOnly = useMatches({ select: matches => matches.some(match => match.staticData.readOnlyStartup) });
      return <AppLocale initial={initialLocales} readOnly={readOnly}>{children}</AppLocale>;
    },
  });

  return router;
};

declare module "@tanstack/react-router" {
  interface StaticDataRouteOption {
    /** Open without the shell's startup sync or writes to locale settings. */
    readOnlyStartup?: boolean;
  }
  interface Register {
    router: ReturnType<typeof getRouter>;
  }
}
