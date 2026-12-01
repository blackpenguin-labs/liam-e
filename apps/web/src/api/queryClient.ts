import { environmentManager, QueryClient } from "@tanstack/react-query";

import { retryUnlessIdentityRefused } from "./callerIdentity";

const retryInBrowser = retryUnlessIdentityRefused();

/**
 * The app's query cache: reads stay fresh for a minute, and an identity refusal is never retried
 * (#229). On the server a read is never retried, as with TanStack Query's own default, so server
 * rendering never waits for retries.
 */
export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: {
        staleTime: 60_000,
        retry: (failureCount, error) => !environmentManager.isServer() && retryInBrowser(failureCount, error),
      },
    },
  });
