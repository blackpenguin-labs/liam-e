// i18n-exempt: recurrence rule literals and day codes.
// The schedule the routine editor offers: a handful of shapes that map to the recurrence rules the
// API accepts (FREQ=DAILY, WEEKLY, MONTHLY and HOURLY). A stored rule of another shape is "custom":
// the editor keeps it as it is and does not offer to edit it.

export const DAYS = ['MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU'] as const
export type Day = typeof DAYS[number]
export type Frequency = 'daily' | 'weekdays' | 'weekly' | 'monthly' | 'hourly'

export type ScheduleForm = {
  frequency: Frequency
  time: string // HH:MM
  days: Day[] // for `weekly`
  monthDay: number // 1..28, for `monthly`
  hours: number // 1..24, for `hourly`
}

const WEEKDAYS: Day[] = ['MO', 'TU', 'WE', 'TH', 'FR']
export const MAX_MONTH_DAY = 28
export const MAX_HOURS = 24
export const defaultSchedule: ScheduleForm = { frequency: 'weekdays', time: '07:00', days: [...WEEKDAYS], monthDay: 1, hours: 4 }

const isDay = (value: string): value is Day => (DAYS as readonly string[]).includes(value)
const parts = (rule: string) => Object.fromEntries(rule.split(';').map(part => part.split('=') as [string, string]))

/** The rule of a form; `weekly` needs at least one day. */
export function ruleOf(form: ScheduleForm): string {
  switch (form.frequency) {
    case 'daily': return 'FREQ=DAILY'
    case 'weekdays': return `FREQ=WEEKLY;BYDAY=${WEEKDAYS.join(',')}`
    case 'weekly': return `FREQ=WEEKLY;BYDAY=${DAYS.filter(day => form.days.includes(day)).join(',')}`
    case 'monthly': return `FREQ=MONTHLY;BYMONTHDAY=${form.monthDay}`
    case 'hourly': return form.hours === 1 ? 'FREQ=HOURLY' : `FREQ=HOURLY;INTERVAL=${form.hours}`
  }
}

/** The form a stored rule and start time show as, or `null` when the editor cannot show the rule. */
export function formOf(startLocal: string, rule: string): ScheduleForm | null {
  const time = /^\d{4}-\d{2}-\d{2}T(\d{2}:\d{2})$/u.exec(startLocal)?.[1]
  if (!time) return null
  const found = parts(rule)
  const keys = Object.keys(found).sort().join(',')
  const base = { ...defaultSchedule, time }
  if (rule === 'FREQ=DAILY') return { ...base, frequency: 'daily' }
  if (found.FREQ === 'WEEKLY' && keys === 'BYDAY,FREQ' && found.BYDAY) {
    const days = found.BYDAY.split(',')
    if (!days.every(isDay) || new Set(days).size !== days.length) return null
    const sorted = DAYS.filter(day => days.includes(day))
    return { ...base, frequency: sorted.join() === WEEKDAYS.join() ? 'weekdays' : 'weekly', days: sorted }
  }
  if (found.FREQ === 'MONTHLY' && keys === 'BYMONTHDAY,FREQ' && /^\d{1,2}$/u.test(found.BYMONTHDAY ?? '')) {
    const day = Number(found.BYMONTHDAY)
    return day >= 1 && day <= MAX_MONTH_DAY ? { ...base, frequency: 'monthly', monthDay: day } : null
  }
  if (found.FREQ === 'HOURLY' && (keys === 'FREQ' || keys === 'FREQ,INTERVAL')) {
    const hours = found.INTERVAL === undefined ? 1 : /^\d{1,3}$/u.test(found.INTERVAL) ? Number(found.INTERVAL) : 0
    return hours >= 1 && hours <= MAX_HOURS ? { ...base, frequency: 'hourly', hours } : null
  }
  return null
}

/** The local date of `now` in a time zone as `YYYY-MM-DD`; falls back to the browser's day. */
export function localDate(now: Date, timeZone: string): string {
  try {
    return new Intl.DateTimeFormat('en-CA', { timeZone, year: 'numeric', month: '2-digit', day: '2-digit' }).format(now)
  } catch {
    return now.toISOString().slice(0, 10)
  }
}

/** The first planned time as local wall time. A routine keeps the day it started on, so a change of
 * the time alone does not move the start; a new routine starts today. */
export function startOf(form: ScheduleForm, previous: string | undefined, timeZone: string, now = new Date()): string {
  return `${previous?.slice(0, 10) ?? localDate(now, timeZone)}T${form.time}`
}

/** A schedule that can be saved: weekly needs a day, a time of day is a valid HH:MM. */
export function validForm(form: ScheduleForm): boolean {
  return /^([01]\d|2[0-3]):[0-5]\d$/u.test(form.time) && (form.frequency !== 'weekly' || form.days.length > 0)
    && (form.frequency !== 'monthly' || (form.monthDay >= 1 && form.monthDay <= MAX_MONTH_DAY))
    && (form.frequency !== 'hourly' || (form.hours >= 1 && form.hours <= MAX_HOURS))
}
