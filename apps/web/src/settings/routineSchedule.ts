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

const MAX_INTERVAL = 366, MAX_HOURLY_INTERVAL = 24 * 366
const isDay = (value: string): value is Day => (DAYS as readonly string[]).includes(value)
const parts = (rule: string) => Object.fromEntries(rule.split(';').map(part => part.split('=') as [string, string]))

export type RuleParts = {
  frequency: 'DAILY' | 'WEEKLY' | 'MONTHLY' | 'HOURLY'
  interval: number
  days: Day[] // BYDAY, Monday first
  monthDays: number[] // BYMONTHDAY; negative values count from the end of the month
  months: number[] // BYMONTH, 1..12
}

const numberList = (value: string | undefined, min: number, max: number): number[] | null => {
  if (value === undefined) return []
  const items = value.split(',')
  // The API reads "05" and "031" as numbers, so leading zeros are valid and only the range limits.
  if (!items.every(item => /^-?\d+$/u.test(item))) return null
  const numbers = [...new Set(items.map(Number))]
  return numbers.every(item => item !== 0 && item >= min && item <= max) ? numbers : null
}

/**
 * The parts of every recurrence rule the API stores on a routine (`api/routines/schedule.py`):
 * daily, weekly and monthly rules with an interval, weekdays, days of the month and months, and
 * hourly rules with an interval. `null` for anything else, so the caller shows the rule as it is.
 */
export function parseRule(rule: string): RuleParts | null {
  const found = new Map<string, string>()
  for (const part of rule.split(';')) {
    const at = part.indexOf('=')
    if (at < 1 || at === part.length - 1 || found.has(part.slice(0, at))) return null
    found.set(part.slice(0, at), part.slice(at + 1))
  }
  const frequency = found.get('FREQ')
  if (frequency !== 'DAILY' && frequency !== 'WEEKLY' && frequency !== 'MONTHLY' && frequency !== 'HOURLY') return null
  const allowed = frequency === 'HOURLY' ? ['FREQ', 'INTERVAL'] : ['FREQ', 'INTERVAL', 'BYDAY', 'BYMONTHDAY', 'BYMONTH']
  if ([...found.keys()].some(key => !allowed.includes(key))) return null
  const step = found.get('INTERVAL')
  // The API takes any number of digits up to its limit: 366 for a calendar rule, 24 × 366 hours.
  const interval = step === undefined ? 1 : /^\d+$/u.test(step) ? Number(step) : 0
  const days = found.get('BYDAY')?.split(',') ?? []
  const monthDays = numberList(found.get('BYMONTHDAY'), -31, 31), months = numberList(found.get('BYMONTH'), 1, 12)
  if (interval < 1 || interval > (frequency === 'HOURLY' ? MAX_HOURLY_INTERVAL : MAX_INTERVAL) || !days.every(isDay) || !monthDays || !months) return null
  // Within a month: the 1st to the 31st, then the days counted from its end, the last one last.
  const position = (day: number) => day > 0 ? day : 100 + day
  return {
    frequency, interval, days: DAYS.filter(day => days.includes(day)),
    monthDays: monthDays.sort((a, b) => position(a) - position(b)), months: months.sort((a, b) => a - b),
  }
}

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
