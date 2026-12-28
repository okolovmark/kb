import type { KbIncoming, KbSentTask } from '../types'

// `kb --json inbox`: the open direct tasks teammates sent (docs/adr/0017); null when the output is not
// that list, an error included (`{"error": ..., "inbox": []}`, which kb prints with exit 0)
export function parseInbox(stdout: string): KbIncoming[] | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  if (typeof raw !== 'object' || raw === null || 'error' in raw) return null
  const found = (raw as { inbox?: unknown }).inbox
  if (!Array.isArray(found)) return null
  const text = (value: unknown): string => (typeof value === 'string' ? value : '')
  return (found as unknown[])
    .filter((t): t is Record<string, unknown> => typeof t === 'object' && t !== null && typeof (t as { id?: unknown }).id === 'number')
    .map(t => ({ id: t.id as number, from: text(t.from), title: text(t.title), created: text(t.created) }))
}

// one toast line per incoming task: who sent it, what it is, and who does it
export function incomingToast(task: KbIncoming): string {
  return `kb: task [${task.id}] from ${task.from}: ${task.title}: ask Claude to do it`
}

// `kb --json sync team`: a toast line per sent task its addressee closed (done) or declined in this
// sync, and per task from a teammate its sender withdrew; null when the output is not a sync's answer,
// an error included
export function syncToasts(stdout: string): string[] | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  if (typeof raw !== 'object' || raw === null || 'error' in raw) return null
  const { done, declined, withdrawn, changes } = raw as Record<string, unknown>
  if (!Array.isArray(done) || !Array.isArray(declined) || !Array.isArray(withdrawn) || !Array.isArray(changes)) return null
  const sent = new Set([...done, ...declined])
  const mine = new Set(withdrawn)
  return (changes as unknown[])
    .filter((c): c is { id: number; changes: string[] } => {
      const change = c as { id?: unknown; changes?: unknown }
      return typeof change.id === 'number' && (sent.has(change.id) || mine.has(change.id)) && Array.isArray(change.changes)
    })
    .map(c => `kb: ${sent.has(c.id) ? 'sent' : 'task'} [${c.id}] ${c.changes.join('; ')}`)
}

// `kb --json sent --all`: the direct tasks sent from here, open and closed, each with where it stands
// in its addressee's kb; null when the output is not that list, an error included (local mode has no
// team server)
export function parseSent(stdout: string): KbSentTask[] | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  if (typeof raw !== 'object' || raw === null || 'error' in raw) return null
  const found = (raw as { sent?: unknown }).sent
  if (!Array.isArray(found)) return null
  const text = (value: unknown): string => (typeof value === 'string' ? value : '')
  return (found as unknown[])
    .filter((t): t is Record<string, unknown> => typeof t === 'object' && t !== null && typeof (t as { id?: unknown }).id === 'number')
    .map(t => ({
      id: t.id as number,
      to: text(t.to),
      title: text(t.title),
      created: text(t.created),
      isOpen: t.open === true,
      state: text(t.state),
    }))
}

// The color of a sent task's state, from kb's phrase (kb/team.py `state`): red where it waits on you
// (declined, or it cannot reach its addressee), yellow while the addressee has not synced, green once
// done; a task still with its addressee, or one closed here, keeps the text color.
export function sentColor(task: KbSentTask): 'red' | 'yellow' | 'green' | undefined {
  if (!task.isOpen) return undefined
  if (task.state.startsWith('declined by ') || task.state.startsWith('not delivered: ')) return 'red'
  if (task.state.startsWith('not delivered yet')) return 'yellow'
  if (task.state.startsWith('done by ')) return 'green'
  return undefined
}
