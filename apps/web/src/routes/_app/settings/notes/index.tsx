// i18n-exempt: route path, public documentation link and CSS classes.
import { createFileRoute } from '@tanstack/react-router'
import { useI18n } from '../../../../i18n/I18n'

export const Route = createFileRoute('/_app/settings/notes/')({ component: NotesSettings })

function NotesSettings() {
  const { texts } = useI18n()
  const notes = texts.notesSettings
  return <div className="grid gap-6">
    <section className="grid gap-3" aria-labelledby="notes-install">
      <h2 className="heading" id="notes-install">{notes.installTitle}</h2>
      <ol className="grid list-decimal gap-2 ps-6">
        <li>{notes.prepare}</li>
        <li>{notes.transfer}</li>
        <li>{notes.add}</li>
      </ol>
      <p><a className="underline" href="https://github.com/blackpenguin-labs/liam-e#apple-notes-setup">{notes.guide}</a></p>
    </section>
    <section className="grid gap-3" aria-labelledby="notes-actions">
      <h2 className="heading" id="notes-actions">{notes.actionsTitle}</h2>
      <ul className="grid list-disc gap-2 ps-6">
        <li>{notes.create}</li>
        <li>{notes.append}</li>
        <li>{notes.find}</li>
      </ul>
      <p>{notes.noMatch}</p>
    </section>
  </div>
}
