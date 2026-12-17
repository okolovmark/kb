import type { KbIncoming } from '../types'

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
    .map(t => ({ id: t.id as number, from: text(t.from), title: text(t.title) }))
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
