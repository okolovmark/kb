import type { KbNotice, KbTask, KbToday } from '../types'

// `kb --json today`; null when the output is not the standup (kb missing, the server unreachable)
export function parseToday(stdout: string): KbToday | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  if (typeof raw !== 'object' || raw === null || !Array.isArray((raw as { tasks?: unknown }).tasks)) return null
  const data = raw as { date?: string; scope?: string; tasks: KbTask[]; quiet?: number; no_summary?: unknown[] }
  return {
    date: data.date ?? '',
    scope: data.scope ?? '',
    tasks: data.tasks,
    quiet: data.quiet ?? 0,
    noSummary: data.no_summary?.length ?? 0,
  }
}

// the scopes that belong to no project: the personal list holds their tasks
const OWN_SCOPES = ['personal', 'global']

// The cwd view carries the global tasks beside the project's, and from a cwd in no scope the tasks of
// every scope: the project list keeps the projects' own, the personal list has the rest
export function projectTasks(data: KbToday): KbToday {
  return { ...data, tasks: data.tasks.filter(task => !OWN_SCOPES.includes(task.scope)) }
}

// `kb --json notices show`; null when the output is not the notices list
export function parseNotices(stdout: string): KbNotice[] | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  const notices = typeof raw === 'object' && raw !== null ? (raw as { notices?: unknown }).notices : undefined
  if (!Array.isArray(notices)) return null
  const text = (value: unknown): string => (typeof value === 'string' ? value : '')
  return (notices as unknown[])
    .filter((n): n is Record<string, unknown> => typeof n === 'object' && n !== null && typeof (n as { id?: unknown }).id === 'number')
    .map(n => ({ id: n.id as number, scope: text(n.scope), title: text(n.title), body: text(n.body) }))
}

export function noticesLabel(count: number): string {
  return count === 1 ? '1 notice' : `${count} notices`
}

export function countByLevel(tasks: readonly KbTask[]): { loud: number; normal: number; others: number; due: number } {
  return {
    loud: tasks.filter(task => task.level >= 3).length,
    normal: tasks.filter(task => task.level === 2).length,
    others: tasks.filter(task => task.level <= 1).length,
    due: tasks.filter(task => task.due !== null).length,
  }
}

export function plusDays(isoDate: string, days: number): string {
  const day = new Date(`${isoDate}T00:00:00Z`)
  day.setUTCDate(day.getUTCDate() + days)
  return day.toISOString().slice(0, 10)
}

// kb's urgency levels (urgency.py LEVEL_NAMES) down to normal; `kb next --all` lists every open task,
// and the ones below normal, whisper and silent alike, are the others
export const LEVELS = [
  { level: 4, name: 'scream', glyph: '◉', color: 'magenta' },
  { level: 3, name: 'loud', glyph: '●', color: 'red' },
  { level: 2, name: 'normal', glyph: '○', color: 'yellow' },
  { level: 0, name: 'others', glyph: '◦', color: 'subtle' },
] as const

export function levelStyle(level: number): (typeof LEVELS)[number] {
  return LEVELS.find(style => level >= style.level) ?? LEVELS[3]
}
