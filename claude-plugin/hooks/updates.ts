import type { KbUpdate } from '../types'

// `kb --json updates`: the open update tasks of the cwd scope; null when the output is not that list,
// an error included (`{"error": ..., "updates": []}`, which kb prints with exit 0)
export function parseUpdates(stdout: string): KbUpdate[] | null {
  let raw: unknown
  try {
    raw = JSON.parse(stdout)
  } catch {
    return null
  }
  if (typeof raw !== 'object' || raw === null || 'error' in raw) return null
  const found = (raw as { updates?: unknown }).updates
  if (!Array.isArray(found)) return null
  const text = (value: unknown): string => (typeof value === 'string' ? value : '')
  return (found as unknown[])
    .filter((u): u is Record<string, unknown> => typeof u === 'object' && u !== null && typeof (u as { id?: unknown }).id === 'number')
    .map(u => ({ id: u.id as number, title: text(u.title), created: text(u.created), pullOnly: u.pull_only !== false }))
}

// one toast line per update: what it is, and who does it
export function updateToast(update: KbUpdate): string {
  return `kb: update [${update.id}] ${update.title}: ask Claude to update`
}
