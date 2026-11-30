// i18n-exempt: route paths.
import { createFileRoute, redirect } from '@tanstack/react-router'

// The MCP accounts live on „Zugriff von außen“ (#219); old links and bookmarks land there.
export const Route = createFileRoute('/_app/settings/mcp/')({
  beforeLoad: () => {
    // oxlint-disable-next-line typescript/only-throw-error -- TanStack Router's redirect is thrown, by design
    throw redirect({ to: '/settings/access', replace: true })
  },
})
