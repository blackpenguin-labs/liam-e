import { useRef } from 'react'
import { IconButton } from './IconButton'

export function FilePicker({ label, disabled, onPick }: { label: string; disabled: boolean; onPick: (files: File[]) => void }) {
  const input = useRef<HTMLInputElement>(null)
  return <>
    <input ref={input} type="file" multiple hidden disabled={disabled} onChange={event => {
      const files = Array.from(event.target.files ?? [])
      event.target.value = ''
      if (files.length) onPick(files)
    }} />
    <IconButton icon="paperclip" label={label} disabled={disabled} onClick={() => input.current?.click()} />
  </>
}
