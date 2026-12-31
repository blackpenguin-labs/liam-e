// i18n-exempt: day codes.
import type { Catalogue } from '../i18n/catalogue'
import { formatDeadline, formatMinuteOfDay, formatMailTime } from '../i18n/format'
import { intlLocale, type Locale } from '../i18n/locales'
import { DAYS, formOf, parseRule, type Day } from './routineSchedule'

const START = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})$/u

/**
 * The complete schedule in words: „Montag bis Freitag um 07:00“, „Alle 2 Wochen am Mo. um 07:00“,
 * „Jeden Monat am 31. um 07:00“. It covers every rule the API stores on a routine, so a card and
 * the list never depend on a preview to say when a routine runs. A rule of another shape is shown
 * as it is stored („Eigener Zeitplan (…)“), never hidden behind a label.
 */
export function scheduleSummary(texts: Catalogue, locale: Locale, startLocal: string, rrule: string): string {
  const t = texts.routines.summary
  const start = START.exec(startLocal), rule = parseRule(rrule)
  if (!start || !rule) return t.custom(rrule)
  const time = formatMinuteOfDay(Number(start[4]) * 60 + Number(start[5]), locale)
  // The shapes the editor offers keep their short wording.
  const form = formOf(startLocal, rrule)
  if (form) {
    switch (form.frequency) {
      case 'daily': return t.daily(time)
      case 'weekdays': return t.weekdays(time)
      case 'weekly': return t.weekly(form.days.map(day => texts.routines.weekdayShort[day]).join(', '), time)
      case 'monthly': return t.monthly(form.monthDay, time)
      case 'hourly': return t.hourly(form.hours, time)
    }
  }
  if (rule.frequency === 'HOURLY') return t.hourly(rule.interval, time)
  // A rule that names no day repeats the day it starts on, unless it names days of the month.
  const first = new Date(Date.UTC(Number(start[1]), Number(start[2]) - 1, Number(start[3])))
  const weekdays: Day[] = rule.days.length ? rule.days : rule.frequency === 'WEEKLY' && !rule.monthDays.length ? [DAYS[(first.getUTCDay() + 6) % 7]!] : []
  const monthDays = rule.monthDays.length ? rule.monthDays : rule.frequency === 'MONTHLY' && !rule.days.length ? [first.getUTCDate()] : []
  const days: string[] = []
  if (monthDays.length) days.push((rule.frequency === 'MONTHLY' ? t.on : t.onlyOn)(monthDays.map(day => t.monthDay(day)).join(', ')))
  if (weekdays.length) {
    // Weekdays are the days of a weekly rule, every such day of a monthly one, and a limit otherwise.
    // A weekly rule that also names days of the month limits itself to those days.
    const wording = rule.frequency === 'WEEKLY' && !monthDays.length ? t.on : rule.frequency === 'MONTHLY' && !monthDays.length ? t.onEvery : t.onlyOn
    days.push(wording(weekdays.map(day => texts.routines.weekdayShort[day]).join(', ')))
  }
  const month = new Intl.DateTimeFormat(intlLocale[locale], { month: 'long', timeZone: 'UTC' })
  const months = rule.months.map(item => month.format(new Date(Date.UTC(2024, item - 1, 1)))).join(', ')
  return [t.every[rule.frequency](rule.interval), days.join(', '), t.at(time)].filter(Boolean).join(' ') + (months ? `, ${t.onlyIn(months)}` : '')
}

/** The first planned time as the wall time it is stored in: „Mo., 29.3., 07:00“. The time zone stands next to it. */
export function startText(startLocal: string, locale: Locale, now = new Date()): string {
  const start = START.exec(startLocal)
  if (!start) return startLocal
  return `${formatDeadline(startLocal.slice(0, 10), now, locale)}, ${formatMinuteOfDay(Number(start[4]) * 60 + Number(start[5]), locale)}`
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

/** The localized reason for a settled run, shared by settings and chat. */
export function routineRunError(texts: Catalogue, code: string): string | undefined {
  const errors: Record<string, string> = texts.routines.runErrors
  return Object.hasOwn(errors, code) ? errors[code] : undefined
}
