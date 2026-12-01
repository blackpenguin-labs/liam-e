import { QueryClient } from "@tanstack/react-query";

import { retryUnlessIdentityRefused } from "./callerIdentity";

/** The app's query cache: reads stay fresh for a minute, and an identity refusal is never retried (#229). */
export const createQueryClient = () =>
  new QueryClient({
    defaultOptions: { queries: { staleTime: 60_000, retry: retryUnlessIdentityRefused() } },
  });
