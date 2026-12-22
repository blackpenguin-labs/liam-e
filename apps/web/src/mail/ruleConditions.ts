// i18n-exempt: API and catalogue keys.
import type { RuleIn } from '../api/generated/types.gen'
import type { Catalogue } from '../i18n/catalogue'

export const conditionFields = [
  ['sender_address', 'except_sender_address', 'sender'],
  ['sender_domain', 'except_sender_domain', 'domain'],
  ['subject_contains', 'except_subject_contains', 'subject'],
  ['recipient', 'except_recipient', 'recipient'],
] as const

export const valueFields = conditionFields.flatMap(([field, exception]) => [field, exception])

export function describeConditions(rule: RuleIn, t: Catalogue['mailFiling'], locale: string) {
  const alternatives = new Intl.ListFormat(locale, { type: 'disjunction' })
  const conditions: string[] = [], exceptions: string[] = []
  for (const [field, exception, label] of conditionFields) {
    const values = rule[field], excluded = rule[exception]
    if (values?.length) conditions.push(`${t[label]}: ${alternatives.format(values)}`)
    if (excluded?.length) exceptions.push(`${t[label]}: ${alternatives.format(excluded)}`)
  }
  if (rule.newsletter) conditions.push(t.newsletter)
  return { conditions, exceptions }
}
