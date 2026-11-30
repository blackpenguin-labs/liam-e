import { useId, type ReactNode } from 'react'

// An on/off setting: the label on the left also toggles it, the description is its accessible
// description. In a collect-then-save view the change waits for the save bar; elsewhere the caller
// applies it at once. `hint` explains why a disabled switch cannot change and stays readable. In a
// list where the visible label repeats („Verwenden“), `name` gives each switch its own accessible name.
export function Switch({ checked, onChange, label, name, description, hint, disabled, busy, className = '' }: {
  checked: boolean
  onChange: (next: boolean) => void
  label: ReactNode
  name?: string
  description?: ReactNode
  hint?: ReactNode
  disabled?: boolean
  busy?: boolean
  className?: string
}) {
  const id = useId()
  const describedBy = [description ? `${id}-description` : '', hint ? `${id}-hint` : ''].filter(Boolean).join(' ') || undefined
  return <div className={`le-switch-row ${className}`}>
    <div className="le-switch-text">
      <label htmlFor={id} className="le-switch-label">{label}</label>
      {description && <span id={`${id}-description`} className="le-switch-description">{description}</span>}
      {hint && <span id={`${id}-hint`} className="le-switch-hint">{hint}</span>}
    </div>
    <button id={id} type="button" role="switch" aria-checked={checked} aria-label={name} aria-describedby={describedBy} aria-busy={busy || undefined}
      disabled={disabled} className="le-switch" onClick={() => onChange(!checked)}>
      <span className="le-switch-thumb" aria-hidden="true" />
    </button>
  </div>
}
