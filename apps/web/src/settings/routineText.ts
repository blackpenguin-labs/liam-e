// i18n-exempt: day codes.
import type { Catalogue } from '../i18n/catalogue'
import { formatMinuteOfDay, formatMailTime } from '../i18n/format'
import type { Locale } from '../i18n/locales'
import { formOf } from './routineSchedule'

/** „Montag bis Freitag um 07:00“: the schedule in words, or „Eigener Zeitplan“ for a rule the editor cannot show. */
export function scheduleSummary(texts: Catalogue, locale: Locale, startLocal: string, rrule: string): string {
  const t = texts.routines.summary
  const form = formOf(startLocal, rrule)
  if (!form) return t.custom
  const [hour, minute] = form.time.split(':').map(Number) as [number, number]
  const time = formatMinuteOfDay(hour * 60 + minute, locale)
  switch (form.frequency) {
    case 'daily': return t.daily(time)
    case 'weekdays': return t.weekdays(time)
    case 'weekly': return t.weekly(form.days.map(day => texts.routines.weekdayShort[day]).join(', '), time)
    case 'monthly': return t.monthly(form.monthDay, time)
    case 'hourly': return t.hourly(form.hours)
  }
}

/** A planned time in the routine's own time zone, so „7 Uhr“ reads as 7 whatever zone the browser is in. */
export function plannedTime(value: string, timeZone: string, locale: Locale, now = new Date()): string {
  try {
    return formatMailTime(new Date(value), now, timeZone, locale)
  } catch {
    return formatMailTime(new Date(value), now, undefined, locale)
  }
}

/** The text of a refused call: the server's code if the catalogue knows it, else the fallback. */
export function routineError(texts: Catalogue, code: string | undefined, fallback: string): string {
  const errors: Record<string, string> = texts.routines.errors
  return code && Object.hasOwn(errors, code) ? errors[code]! : fallback
}
