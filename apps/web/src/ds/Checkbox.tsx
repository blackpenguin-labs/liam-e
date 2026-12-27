import type { ComponentPropsWithoutRef, ReactNode } from 'react'

export function Checkbox({ children, ...props }: Omit<ComponentPropsWithoutRef<'input'>, 'type' | 'className' | 'children'> & { children: ReactNode }) {
  return <label className="le-checkbox"><input {...props} type="checkbox" className="le-check" />{children}</label>
}
