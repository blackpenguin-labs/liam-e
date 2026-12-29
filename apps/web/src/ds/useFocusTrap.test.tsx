// i18n-exempt: test labels, DOM attributes and source patterns.
import { afterEach, expect, mock, test } from 'bun:test'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { readFileSync } from 'node:fs'
import { Composer } from './Composer'
import { useFocusTrap } from './useFocusTrap'

afterEach(() => { cleanup(); mock.restore() })

function Dialog({ name, onClose, hold }: { name: string; onClose: () => void; hold?: boolean }) {
  const ref = useFocusTrap(true, onClose, hold)
  return <div ref={ref} role="dialog" aria-modal="true" aria-label={name} tabIndex={-1}><button>{name} first</button><button>{name} last</button></div>
}

/** An editor and a question that opens over it, as a notification click does (`pwa/OpenTargetPrompt.tsx`). */
function stack(hold = false) {
  const closeEditor = mock(() => {}), closeQuestion = mock(() => {})
  const tree = (editor: boolean, question: boolean) => <>
    <button>Opener</button>
    {editor && <Dialog name="Editor" onClose={closeEditor} />}
    {question && <Dialog name="Question" onClose={closeQuestion} hold={hold} />}
  </>
  const view = render(tree(false, false))
  const opener = screen.getByRole('button', { name: 'Opener' })
  opener.focus()
  const show = (editor: boolean, question: boolean) => view.rerender(tree(editor, question))
  return { closeEditor, closeQuestion, opener, show }
}

const button = (name: string) => screen.getByRole('button', { name })

test('Escape and Tab reach only the dialog on top; the one beneath takes over when it closes', () => {
  const { closeEditor, closeQuestion, opener, show } = stack()
  show(true, false)
  expect(document.activeElement).toBe(button('Editor first'))
  show(true, true)
  expect(document.activeElement).toBe(button('Question first'))

  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(closeQuestion).toHaveBeenCalledTimes(1)
  // The editor listened first and would have closed, discarding what it holds.
  expect(closeEditor).not.toHaveBeenCalled()

  // Tab stays in the question in both directions, even from an element outside it.
  button('Question last').focus()
  fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
  expect(document.activeElement).toBe(button('Question first'))
  fireEvent.keyDown(document.activeElement!, { key: 'Tab', shiftKey: true })
  expect(document.activeElement).toBe(button('Question last'))
  button('Editor last').focus()
  fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
  expect(document.activeElement).toBe(button('Question first'))

  show(true, false)
  // The focus returns into the editor, and now the keyboard is the editor's again.
  expect(document.activeElement).toBe(button('Editor first'))
  button('Editor last').focus()
  fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
  expect(document.activeElement).toBe(button('Editor first'))
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(closeEditor).toHaveBeenCalledTimes(1)
  expect(closeQuestion).toHaveBeenCalledTimes(1)

  show(false, false)
  expect(document.activeElement).toBe(opener)
  // No dialog is open: the key is nobody's.
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(closeEditor).toHaveBeenCalledTimes(1)
  expect(closeQuestion).toHaveBeenCalledTimes(1)
})

test('an Escape that something inside the top dialog handled closes neither dialog', () => {
  const { closeEditor, closeQuestion, show } = stack()
  show(true, true)
  const handled = new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })
  handled.preventDefault()
  document.dispatchEvent(handled)
  expect(closeQuestion).not.toHaveBeenCalled()
  expect(closeEditor).not.toHaveBeenCalled()
})

test('a dialog that closes beneath another leaves the focus on top and passes on where it returns', () => {
  const { closeEditor, closeQuestion, opener, show } = stack()
  show(true, false)
  show(true, true)

  // The editor finishes on its own, for example when its save comes back.
  show(false, true)
  expect(document.activeElement).toBe(button('Question first'))
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(closeQuestion).toHaveBeenCalledTimes(1)
  expect(closeEditor).not.toHaveBeenCalled()

  // The question started from a button of the editor, which is gone.
  show(false, false)
  expect(document.activeElement).toBe(opener)
})

test('a dialog that holds the focus takes it back from anything beneath and returns it there when it closes', () => {
  const { opener, show } = stack(true)
  show(true, false)
  show(true, true)
  button('Question last').focus()

  // The editor claims the focus, as it does after a save that failed. Without `hold` it would keep it.
  button('Editor last').focus()
  // The focus is back where it was in the question, not on its first button.
  expect(document.activeElement).toBe(button('Question last'))
  opener.focus()
  expect(document.activeElement).toBe(button('Question last'))
  button('Editor last').focus()

  // The claim was only postponed: the focus goes there once the question is answered.
  show(true, false)
  expect(document.activeElement).toBe(button('Editor last'))
})

test('a dialog that opens while another holds the focus opens beneath it', () => {
  const { closeEditor, closeQuestion, opener, show } = stack(true)
  show(false, true)
  expect(document.activeElement).toBe(button('Question first'))

  // The editor opens late, for example when something it waited for arrives.
  show(true, true)
  expect(document.activeElement).toBe(button('Question first'))
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(closeQuestion).toHaveBeenCalledTimes(1)
  expect(closeEditor).not.toHaveBeenCalled()

  // With the question gone the editor has the focus and the keyboard, and returns the focus to the opener.
  show(true, false)
  expect(document.activeElement).toBe(button('Editor first'))
  fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
  expect(closeEditor).toHaveBeenCalledTimes(1)
  show(false, false)
  expect(document.activeElement).toBe(opener)
})

test('the composer’s open options ignore an Escape that belongs to a dialog above them', async () => {
  const original = window.matchMedia
  window.matchMedia = (() => ({ matches: true, addEventListener() {}, removeEventListener() {} })) as unknown as typeof window.matchMedia
  try {
    const close = mock(() => {})
    const tree = (question: boolean) => <>
      <Composer value="" onChange={() => {}} onSubmit={() => {}} onStop={() => {}} busy={false} placeholder="Frage" controls={<button>Favoriten</button>} />
      {question && <Dialog name="Question" onClose={close} />}
    </>
    const view = render(tree(false))
    fireEvent.click(screen.getByRole('button', { name: 'Weitere Optionen' }))
    await screen.findByRole('group', { name: 'Weitere Optionen' })
    view.rerender(tree(true))

    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(close).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('group', { name: 'Weitere Optionen' })).toBeTruthy()
    expect(document.activeElement).toBe(button('Question first'))

    // Without the dialog the key is the options' again.
    view.rerender(tree(false))
    fireEvent.keyDown(document.body, { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Weitere Optionen' })).toBeNull()
  } finally { window.matchMedia = original }
})

test('every dialog of the app takes its keys through the focus trap, so it stacks like the others', async () => {
  const root = new URL('..', import.meta.url).pathname
  const dialogs: string[] = []
  for await (const file of new Bun.Glob('**/*.tsx').scan({ cwd: root })) {
    if (file.includes('.test.')) continue
    const source = readFileSync(`${root}${file}`, 'utf8')
    if (!source.includes('role="dialog"')) continue
    dialogs.push(file)
    expect({ file, trapped: /useFocusTrap\(/u.test(source) }).toEqual({ file, trapped: true })
  }
  // The notification question and an editor it can open over are among them.
  expect(dialogs).toEqual(expect.arrayContaining(['pwa/OpenTargetPrompt.tsx', 'calendar/EventDialog.tsx', 'tasks/TaskDetail.tsx', 'settings/SettingsSave.tsx']))
})
