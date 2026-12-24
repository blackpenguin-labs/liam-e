// i18n-exempt: synthetic routes, browser API names and test labels.
import { afterEach, expect, test } from 'bun:test'
import { createMemoryHistory, createRootRoute, createRoute, createRouter, Outlet, RouterProvider } from '@tanstack/react-router'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { OPEN_TARGET_MESSAGE } from './target'
import { useOpenTarget } from './useOpenTarget'

type Listener = (event: MessageEvent) => void

let listeners: Set<Listener>

function setup(path: string) {
  listeners = new Set()
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true,
    value: {
      addEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.add(listener) },
      removeEventListener: (type: string, listener: Listener) => { if (type === 'message') listeners.delete(listener) },
    },
  })
  // What the owner typed lives above the pages, like the chat session in the app's shell.
  function Layout() {
    useOpenTarget()
    const [draft, setDraft] = useState('')
    return <><input aria-label="draft" value={draft} onChange={event => setDraft(event.target.value)} /><Outlet /></>
  }
  const root = createRootRoute({ component: Layout })
  const page = (route: string, text: string) => createRoute({ getParentRoute: () => root, path: route, component: () => <p>{text}</p> })
  const router = createRouter({
    routeTree: root.addChildren([page('/', 'Chat'), page('/accounts', 'Accounts'), page('/notifications', 'Notifications')]),
    history: createMemoryHistory({ initialEntries: [path] }),
  })
  return { router, view: render(<RouterProvider router={router} />) }
}

async function workerSays(data: unknown): Promise<void> {
  await act(async () => { for (const listener of listeners) listener({ data } as MessageEvent) })
}

afterEach(() => {
  cleanup()
  delete (navigator as { serviceWorker?: unknown }).serviceWorker
})

test('a notification click moves the open window through the router and keeps what was typed', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')
  fireEvent.change(screen.getByLabelText('draft'), { target: { value: 'not sent yet' } })

  await workerSays({ type: OPEN_TARGET_MESSAGE, target: '/accounts?from=push' })

  await screen.findByText('Accounts')
  expect(router.state.location.href).toBe('/accounts?from=push')
  // The same document and the same component instances: nothing was reloaded.
  expect((screen.getByLabelText('draft') as HTMLInputElement).value).toBe('not sent yet')
})

test('a target that would leave the app leads to the notification list instead', async () => {
  const { router } = setup('/')
  await screen.findByText('Chat')

  await workerSays({ type: OPEN_TARGET_MESSAGE, target: '/\t/other.example.test/' })

  await screen.findByText('Notifications')
  expect(router.state.location.pathname).toBe('/notifications')
})

test('other messages move nothing, and the listener goes with the page', async () => {
  const { router, view } = setup('/')
  await screen.findByText('Chat')

  for (const data of [null, 'text', { target: '/accounts' }, { type: 'other', target: '/accounts' }]) await workerSays(data)
  await waitFor(() => expect(router.state.status).toBe('idle'))
  expect(router.state.location.pathname).toBe('/')

  expect(listeners.size).toBe(1)
  view.unmount()
  expect(listeners.size).toBe(0)
})
