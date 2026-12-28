import { describe, expect, mock, test } from 'claude-code/testing'
import type { On } from 'claude-code'
import type { MockClock } from 'claude-code/testing'

import {
  EMPTY_JOURNAL,
  closePrompt,
  commitDirOf,
  commitsIn,
  kbWritesIn,
  parseJournalReply,
  prUrlsIn,
  sinceSummary,
  writesSummary,
} from '../hooks/journal'
import { parseNode } from '../hooks/node'
import { noticesLabel, parseNotices, parseToday, plusDays, projectTasks } from '../hooks/today'
import { incomingToast, parseInbox, parseSent, sentColor, syncToasts } from '../hooks/team'
import { parseUpdates, updateToast } from '../hooks/updates'
import type { KbNotice } from '../types'

const ROOT = '/p'
const SID = 'sid-1'
const ODOO_TASK = 'https://odoo.example.com/web#id=101&model=project.task&view_type=form'
const TODAY = JSON.stringify({
  date: '2026-10-07',
  scope: 'proj',
  quiet: 0,
  no_summary: [],
  tasks: [
    { id: 207, level: 3, name: 'loud', reason: '30 working days', title: 'part standard', scope: 'proj', sched: 'age', due: null },
    { id: 282, level: 2, name: 'normal', reason: 'decide (T+0)', title: 'payment terms', scope: 'proj', sched: 'soft', due: '2026-10-07', odoo_url: ODOO_TASK },
    { id: 742, level: 1, name: 'whisper', reason: '9 working days', title: 'estimate seed', scope: 'proj', sched: 'age', due: null },
    { id: 760, level: 0, name: 'silent', reason: '2 working days', title: 'fresh thread', scope: 'proj', sched: 'age', due: null },
    // the cwd view carries the global tasks too
    { id: 1207, level: 0, name: 'silent', reason: 'T-21', title: 'consolidate', scope: 'global', sched: 'soft', due: '2026-10-28' },
  ],
})
// `kb --json next --all --scope personal`: the personal tasks and the global ones
const PERSONAL = JSON.stringify({
  date: '2026-10-07',
  scope: 'personal',
  quiet: 0,
  no_summary: [],
  tasks: [
    { id: 311, level: 2, name: 'normal', reason: 'T-2', title: 'renew passport', scope: 'personal', sched: 'soft', due: '2026-10-09' },
    { id: 1207, level: 0, name: 'silent', reason: 'T-21', title: 'consolidate', scope: 'global', sched: 'soft', due: '2026-10-28' },
  ],
})
const USAGE = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 }
const BAND = {
  plugin: 'kb',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 10,
    bodyColumns: 120,
    scroll: { offset: 0, bodyRows: 9 },
    view: {},
  },
} as const
const PANE = {
  plugin: 'kb',
  component: 'Pane',
  requestId: 'kb-today',
  props: { title: 'kb today', isFocused: true, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 30 }, view: {} },
} as const

const SHOW = JSON.stringify({
  id: 207, kind: 'task', scope: 'proj', title: 'part standard', body: 'reviewed **twice**', tags: ['ready_for_review'], odoo_url: ODOO_TASK,
  sched: 'age', due: null, done_at: null, urgency: { level: 3, name: 'loud', reason: '30 working days' },
  links: [{ type: 'TOUCHED', direction: '<-', id: 592, title: 'requests' }],
  events: [{ kind: 'shown', at: '2026-10-07T02:33:32+00:00', note: null }],
})
const NOTICE_A: KbNotice = { id: 901, scope: 'proj', title: 'kb upgraded', body: 'first line\n\nafter a blank' }
const NOTICE_B: KbNotice = { id: 902, scope: 'global', title: 'backup restored', body: '' }
// two rows of `kb --json updates`
const UPDATE_A = {
  id: 412, key: 'proj:update:2026-10-07-postgres-18', scope: 'proj', title: 'Move the dev database to PostgreSQL 18',
  summary: null, created: '2026-10-07', pull_only: true, commit: 'c0ffee',
}
const UPDATE_B = {
  id: 413, key: 'proj:update:2026-10-07-setup', scope: 'proj', title: 'Re-run the project setup',
  summary: null, created: '2026-10-07', pull_only: false, commit: 'c0ffee',
}
type Submitted = { text: string; origin: unknown }

type Use = { tool_use_id: string; tool: string; input: Record<string, unknown>; text?: string }

type Panes = { list: { id: string; isShown: boolean }[]; calls: string[] }

function engine(
  on: On,
  runs: string[][],
  history: Use[] = [],
  panes: Panes = { list: [], calls: [] },
  submitted: Submitted[] = [],
  // the notices kb holds: `notices show` prints them, `notices dismiss` takes one out
  waiting: KbNotice[] = [],
  // kb's session records and the root's scope (null: in no scope); without it every kb call succeeds
  sessions?: { ids: Set<string>; scope: string | null },
  // the open updates `kb --json updates` prints (the rows as kb writes them), and the toasts shown;
  // with an error, the sync fails and the list is kb's error answer
  updates: { open?: Record<string, unknown>[]; toasts?: string[]; error?: string } = {},
  // what `kb --json sync team` answers, the open direct tasks `kb --json inbox` prints, and the tasks
  // `kb --json sent --all` prints (an error string: kb's error answer, as in local mode)
  team: { sync?: Record<string, unknown>; inbox?: Record<string, unknown>[]; sent?: Record<string, unknown>[] | string } = {},
  // the body the session's record holds (undefined: kb has no record of it), what kb prints in its place
  // when it cannot give the record, and the journal requests made
  journals: { body?: string; broken?: string; prompts?: string[] } = {},
): MockClock {
  mock.env(on, { TMPDIR: '/t' })
  mock.store(on)
  const clock = mock.clock(on)
  on('session.start', (_$, e) => ({ cwd: e.cwd }))
  on('session.root', () => ({ value: ROOT }))
  on('session.id', () => ({ value: SID }))
  on('command.register', (_$, e) => ({ value: { command: e.name } }))
  on('tool.register', (_$, e) => ({ value: { tool: `mcp__kb__${e.name}` } }))
  on('ui.open', (_$, e) => {
    panes.calls.push(`open ${e.id}`)
    return { value: { isPlaced: true } }
  })
  on('ui.close', (_$, e) => {
    panes.calls.push(`close ${e.id}`)
    return { value: undefined }
  })
  on('ui.panes', () => ({
    value: panes.list.map(pane => ({ ...pane, title: pane.id, isFocused: false, isPlaced: true })),
  }))
  on('ui.toast', (_$, e) => {
    updates.toasts?.push(e.text)
    return { value: undefined }
  })
  on('prompt.submit', (_$, e) => {
    submitted.push({ text: e.text, origin: e.origin })
    return { text: e.text }
  })
  on('ui.log', () => ({ value: undefined }))
  on('fs.write', () => ({ value: undefined }))
  on('session.messages', () => ({ value: [{ role: 'assistant', text: '', toolUses: history }] }))
  on('model.fork', (_$, e) => {
    journals.prompts?.push(e.prompt)
    return { value: { isAnswered: true, text: 'TITLE: Mods for kb\n\nIntent: x\n\nDone:\n- y', usage: USAGE } }
  })
  on('process.run', (_$, e) => {
    runs.push([...e.argv])
    const ran = (exitCode: number, stdout: string, stderr: string) => ({
      value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false },
    })
    if (sessions !== undefined && e.argv[0] === 'kb') {
      const [, verb, sub, , id = ''] = e.argv
      if (verb === 'scope' && sub === 'which') {
        return sessions.scope === null ? ran(3, '', `${e.argv[3]} is in no scope\n`) : ran(0, `${sessions.scope}\n`, '')
      }
      if (verb === 'session' && sub === 'open') sessions.ids.add(id)
      if (verb === 'session' && sub === 'close' && !sessions.ids.has(id)) return ran(1, '', `Error: no session ${id}\n`)
    }
    if (e.argv[1] === 'notices' && e.argv[2] === 'dismiss') {
      const at = waiting.findIndex(notice => String(notice.id) === e.argv[3])
      if (at >= 0) waiting.splice(at, 1)
    }
    const notices = JSON.stringify({ date: '2026-10-07', scope: 'proj', notices: waiting })
    if (updates.error !== undefined && e.argv[1] === 'sync') return ran(0, '', `kb sync git: ${updates.error}\n`)
    const open = JSON.stringify(
      updates.error !== undefined
        ? { error: updates.error, updates: [] }
        : { date: '2026-10-07', scope: 'proj', updates: updates.open ?? [] },
    )
    const joined = e.argv.join(' ')
    if (joined === 'kb --json session current') {
      if (journals.broken !== undefined) return ran(0, journals.broken, '')
      if (journals.body === undefined || e.init?.env?.KB_SESSION !== SID) return ran(1, '', 'Error: no open session\n')
      return ran(0, JSON.stringify({ id: 2, session_id: SID, body: journals.body }), '')
    }
    if (joined === 'kb --json sync team') {
      return ran(0, JSON.stringify(team.sync ?? { read: 2, done: [], declined: [], withdrawn: [], changes: [] }), '')
    }
    if (joined === 'kb --json sent --all') {
      if (typeof team.sent === 'string') return ran(1, '', `Error: ${team.sent}\n`)
      return ran(0, JSON.stringify({ date: '2026-10-07', scope: 'proj', sent: team.sent ?? [] }), '')
    }
    if (joined === 'kb --json inbox') {
      return ran(0, JSON.stringify({ date: '2026-10-07', scope: 'proj', inbox: team.inbox ?? [] }), '')
    }
    const stdout =
      e.argv[0] === 'git'
        ? 'beef123 [FIX] quiet commit\n'
        : e.argv[1] !== '--json'
          ? ''
          : e.argv[2] === 'show'
            ? SHOW
            : e.argv[2] === 'notices'
              ? notices
              : e.argv[2] === 'updates'
                ? open
                : e.argv.includes('personal')
                  ? PERSONAL
                  : TODAY
    return { value: { exitCode: 0, stdout, stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  // a commit with -q prints nothing; any other call answers with a commit line
  on('tool.call', (_$, e) => ({
    result: { ok: true },
    text: String((e as { command?: unknown }).command ?? '').includes(' -q') ? '' : '[16.0 abc1234] [FIX] x: y\n 1 file changed',
  }))
  on('session.cwd', () => ({ value: ROOT }))
  on('ui.render', ($, e) => {
    const { Box } = $.ui.resolve(e)
    return <Box />
  })
  return clock
}

describe('parsers', () => {
  test('commits, PR urls, kb writes and a summary write', async () => {
    expect(commitsIn('[kio-1 0a1b2c3] [FIX] m: x\n 2 files changed')).toEqual(['0a1b2c3 [FIX] m: x (kio-1)'])
    expect(prUrlsIn('https://github.com/o/r/pull/12\nhttps://github.com/o/r/pull/12')).toEqual(['https://github.com/o/r/pull/12'])
    expect(kbWritesIn('kb done 207 "ok" && kb session note "n"')).toEqual(['kb done 207 "ok"', 'kb session note "n"'])
    expect(kbWritesIn('kb show 207')).toEqual([])
    expect(kbWritesIn('KB_SESSION=abc kb session note "n"')).toEqual(['kb session note "n"'])
    expect(writesSummary('kb session close --body-file /tmp/b.md')).toBe(true)
    expect(writesSummary('kb session close --id x')).toBe(false)
    expect(writesSummary('KB_SESSION=x kb session close --id x --body-file /t/b.md')).toBe(true)
    expect(writesSummary("python3 - <<'EOF'\nexpect(writesSummary('kb session close --body-file /tmp/b.md'))\nEOF")).toBe(false)
    expect(commitDirOf('git -C /r/kb commit -q -m x', '/p')).toBe('/r/kb')
    expect(commitDirOf('git add -A && git commit -m x', '/p')).toBe('/p')
    expect(commitDirOf('git -C "$PROJ" commit -m x', '/p')).toBe(null)
    expect(commitDirOf('K=/r/kb; git -C $K add -A && git -C $K commit -q -F - <<EOF', '/p')).toBe('/r/kb')
    expect(commitDirOf('git status', '/p')).toBe(null)
    const done = { ...EMPTY_JOURNAL, files: ['a', 'b'], summarized: true, mark: 2 }
    expect(sinceSummary(done)).toBe(0)
    expect(sinceSummary({ ...done, files: ['a', 'b', 'c'] })).toBe(1)
    expect(sinceSummary({ ...EMPTY_JOURNAL, files: ['a'] })).toBe(0)
  })

  test('today, dates and the reply', async () => {
    expect(parseToday(TODAY)?.tasks.length).toBe(5)
    expect(parseToday('kb: NO MEMORY')).toBe(null)
    // the project list drops what belongs to no project, from a cwd in no scope as well
    const view = (scope: string) => ({ id: 1, level: 0, name: 'silent', reason: '', title: scope, scope, sched: 'age', due: null, odoo_url: null })
    const all = { date: '2026-10-07', scope: 'all', quiet: 0, noSummary: 0, tasks: ['proj', 'personal', 'other', 'global'].map(view) }
    expect(projectTasks(all).tasks.map(task => task.scope)).toEqual(['proj', 'other'])
    expect(projectTasks(all).scope).toBe('all')
    expect(plusDays('2026-10-28', 7)).toBe('2026-11-04')
    expect(parseJournalReply('TITLE: t\n\nIntent: i')).toEqual({ title: 't', body: 'Intent: i' })
    expect(parseNode(SHOW)?.links[0]?.id).toBe(592)
    expect(parseNode('{"error": "no such record"}')).toBe(null)
  })

  test('notices', async () => {
    const shown = JSON.stringify({ date: '2026-10-07', scope: 'proj', notices: [NOTICE_A, { title: 'no id' }, NOTICE_B] })
    expect(parseNotices(shown)).toEqual([NOTICE_A, NOTICE_B])
    expect(parseNotices(JSON.stringify({ date: '2026-10-07', scope: 'proj', notices: [] }))).toEqual([])
    // the standup is not the notices list, nor is an error
    expect(parseNotices(TODAY)).toBe(null)
    expect(parseNotices('kb: NO MEMORY')).toBe(null)
    expect(noticesLabel(1)).toBe('1 notice')
    expect(noticesLabel(3)).toBe('3 notices')
  })

  test('updates', async () => {
    const shown = JSON.stringify({ date: '2026-10-07', scope: 'proj', updates: [UPDATE_A, { title: 'no id' }, UPDATE_B] })
    expect(parseUpdates(shown)).toEqual([
      { id: 412, title: 'Move the dev database to PostgreSQL 18', created: '2026-10-07', pullOnly: true },
      { id: 413, title: 'Re-run the project setup', created: '2026-10-07', pullOnly: false },
    ])
    // kb prints an error with exit 0 and an empty list: no list at all, not "up to date"
    expect(parseUpdates(JSON.stringify({ error: 'kb server unreachable', updates: [] }))).toBe(null)
    expect(parseUpdates(TODAY)).toBe(null)
    expect(parseUpdates('kb: NO MEMORY')).toBe(null)
    expect(updateToast({ id: 412, title: 'Move the dev database', created: '2026-10-07', pullOnly: true })).toBe(
      'kb: update [412] Move the dev database: ask Claude to update',
    )
  })

  test("the close prompt's kb add names a scope kb add takes", async () => {
    expect(closePrompt('proj', SID)).toContain('a new task (kb add "<title>" --scope proj)')
    expect(closePrompt('', SID)).toContain('a new task (kb add "<title>")')
    // from a cwd in no scope the standup reads 'all', which kb add refuses, and no flag fails there too
    const noScope = closePrompt('all', SID)
    expect(noScope).not.toContain('--scope all')
    expect(noScope).toContain(
      'a new task (kb add "<title>" --scope <scope>, the scope of the records it relates to, global when none)',
    )
  })
})

test('the band counts the standup; done asks before it closes', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs)
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })

  for (const surface of ['terminal', 'desktop'] as const) {
    const band = await $.ui.mount({ ...BAND, surface })
    expect(await band.find({ text: 'my todo' })).toBeDefined()
    expect(await band.find({ text: '1 loud' })).toBeDefined()
    expect(await band.find({ text: '1 due' })).toBeDefined()
    expect(await band.find({ text: '2 others' })).toBeDefined()
    expect(await band.find({ text: /notice/ })).toBeUndefined()
    // no tips: nothing reveals on hover, nothing underlines
    expect(JSON.stringify(await band.drawn())).not.toMatch(/"hover"|"display":"none"/)
    await band.unmount()
  }

  const pane = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all'])
  expect(await pane.find({ text: /^my todo \d{4}-\d{2}-\d{2}$/ })).toBeDefined()
  expect(await pane.find({ text: 'proj · 2 on the standup · 2 others' })).toBeDefined()
  expect(await pane.find({ key: 'kb-notices' })).toBeUndefined()
  // whisper and silent alike fold under others
  expect(await pane.find({ key: 'group-others' })).toBeDefined()
  expect(await pane.find({ key: 'group-whisper' })).toBeUndefined()
  expect(await pane.find({ key: 'task-742' })).toBeUndefined()
  expect(await pane.find({ key: 'task-760' })).toBeUndefined()
  await pane.press({ key: 'kb-others' })
  expect(await pane.find({ key: 'task-742' })).toBeDefined()
  expect(await pane.find({ key: 'task-760' })).toBeDefined()
  await pane.press({ key: 'done-207' })
  expect(runs.some(argv => argv[1] === 'done')).toBe(false)
  expect(await pane.find({ text: 'close [207]?' })).toBeDefined()
  await pane.press({ key: 'yes-207' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', 'done', '207'])
  await pane.press({ key: 'week-282' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', 'snooze', '282', '2026-10-14'])
  await pane.unmount()
})

test('the band opens two lists: the project, and personal with the global tasks', async ($, on) => {
  const runs: string[][] = []
  engine(on, runs)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all'])
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all', '--scope', 'personal'])

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  // the counts are the project's own: the cwd view's global task, silent with a due date, is in neither
  expect(await band.find({ text: '2 others' })).toBeDefined()
  expect(await band.find({ text: '1 due' })).toBeDefined()
  expect((await band.find({ key: 'kb-open' }))?.props.label).toBe('project')
  expect((await band.find({ key: 'kb-open-personal' }))?.props.label).toBe('personal + global (2)')

  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await pane.press({ key: 'kb-others' })
  expect(await pane.find({ text: 'proj · 2 on the standup · 2 others' })).toBeDefined()
  expect(await pane.find({ key: 'task-760' })).toBeDefined()
  expect(await pane.find({ key: 'task-1207' })).toBeUndefined()

  await band.press({ key: 'kb-open-personal' })
  expect(await pane.find({ text: 'personal + global · 1 on the standup · 1 others' })).toBeDefined()
  expect(await pane.find({ key: 'task-311' })).toBeDefined()
  expect(await pane.find({ key: 'task-1207' })).toBeDefined()
  expect(await pane.find({ key: 'task-207' })).toBeUndefined()

  await band.press({ key: 'kb-open' })
  expect(await pane.find({ key: 'task-207' })).toBeDefined()
  expect(await pane.find({ key: 'task-311' })).toBeUndefined()

  // the pane names the other list and switches to it by itself
  expect((await pane.find({ key: 'kb-switch' }))?.props.label).toBe('→ personal + global')
  await pane.press({ key: 'kb-switch' })
  expect(await pane.find({ key: 'task-311' })).toBeDefined()
  expect((await pane.find({ key: 'kb-switch' }))?.props.label).toBe('→ project')
  await pane.unmount()
  await band.unmount()
})

test('notices sit above the standup, a card each with the whole body', async ($, on) => {
  const runs: string[][] = []
  engine(on, runs, [], { list: [], calls: [] }, [], [{ ...NOTICE_A }, { ...NOTICE_B }])
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  expect(runs).toContainEqual(['kb', '--json', 'notices', 'show'])

  for (const surface of ['terminal', 'desktop'] as const) {
    const pane = await $.ui.mount({ ...PANE, surface })
    const boxes = (await pane.findAll({ type: 'Box' })).map(box => box.key)
    expect(boxes.indexOf('kb-head')).toBeLessThan(boxes.indexOf('kb-notices'))
    expect(boxes.indexOf('kb-notices')).toBeLessThan(boxes.indexOf('kb-legend'))
    expect(boxes.indexOf('kb-notices')).toBeLessThan(boxes.indexOf('group-loud'))
    expect(await pane.find({ text: '✉ notices' })).toBeDefined()
    // a CSS surface draws the card bordered; the terminal gets plain rows
    const card = await pane.find({ key: 'notice-901' })
    expect(card?.props.borderStyle).toBe(surface === 'terminal' ? undefined : 'round')
    expect(await pane.find({ type: 'Text', text: 'kb upgraded' })).toBeDefined()
    expect(await pane.find({ type: 'Text', text: 'backup restored' })).toBeDefined()
    // the body whole, a row per line, the blank line kept
    const rows = (await pane.findAll({ type: 'Text' })).map(text => text.text)
    const first = rows.indexOf('first line')
    expect(rows.slice(first, first + 3)).toEqual(['first line', ' ', 'after a blank'])
    expect(await pane.find({ key: 'dismiss-901' })).toBeDefined()
    expect(await pane.find({ key: 'dismiss-902' })).toBeDefined()
    // a notice is no task: no open, done or snooze on it
    expect(await pane.find({ key: 'open-901' })).toBeUndefined()
    expect(await pane.find({ key: 'done-901' })).toBeUndefined()
    await pane.unmount()
  }
})

test('dismiss runs kb from a timer, then the card and at last the block leave', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [{ ...NOTICE_A }, { ...NOTICE_B }])
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })

  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  runs.length = 0
  await pane.press({ key: 'dismiss-901' })
  // the press returns at once: nothing has run yet
  expect(runs).toEqual([])
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', 'notices', 'dismiss', '901'])
  expect(runs).toContainEqual(['kb', '--json', 'notices', 'show'])
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all'])
  expect(await pane.find({ key: 'notice-901' })).toBeUndefined()
  expect(await pane.find({ key: 'notice-902' })).toBeDefined()

  await pane.press({ key: 'dismiss-902' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', 'notices', 'dismiss', '902'])
  expect(await pane.find({ key: 'kb-notices' })).toBeUndefined()
  expect(await pane.find({ key: 'kb-head' })).toBeDefined()
  expect(await pane.find({ key: 'task-207' })).toBeDefined()
  await pane.unmount()
})

test('the band shows the notices apart from the level counts', async ($, on) => {
  const runs: string[][] = []
  const waiting = [{ ...NOTICE_A }]
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], waiting)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })

  for (const surface of ['terminal', 'desktop'] as const) {
    const band = await $.ui.mount({ ...BAND, surface })
    expect(await band.find({ text: /^1 notice$/ })).toBeDefined()
    // the levels count the standup alone, which kb keeps notices out of
    expect(await band.find({ text: '1 loud' })).toBeDefined()
    expect(await band.find({ text: '1 normal' })).toBeDefined()
    expect(await band.find({ text: '2 others' })).toBeDefined()
    await band.unmount()
  }

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  waiting.push({ ...NOTICE_B })
  await pane.press({ key: 'kb-refresh' })
  await clock.advance(0)
  expect(await band.find({ text: /^2 notices$/ })).toBeDefined()
  await pane.press({ key: 'dismiss-901' })
  await clock.advance(0)
  await pane.press({ key: 'dismiss-902' })
  await clock.advance(0)
  expect(await band.find({ text: /notice/ })).toBeUndefined()
  expect(await band.find({ text: '1 loud' })).toBeDefined()
  await pane.unmount()
  await band.unmount()
})

test('close session asks Claude for the full close; the row tracks closed and what came after', async ($, on) => {
  const runs: string[][] = []
  const submitted: Submitted[] = []
  engine(on, runs, [], { list: [], calls: [] }, submitted)
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'Edit', file_path: '/p/src/a.py', old_string: 'a', new_string: 'b' })
  await $.tool.call({ tool: 'Bash', command: 'git -C src commit -m "[FIX] x: y"' })

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await band.find({ text: 'not closed' })).toBeDefined()
  expect(await band.find({ text: '1 files · 1 commits · 0 PRs · 0 kb writes' })).toBeDefined()
  await band.press({ key: 'kb-close' })
  expect(submitted.length).toBe(1)
  expect(submitted[0]?.origin).toMatchObject({ kind: 'plugin', asUser: true })
  expect(submitted[0]?.text).toContain('mcp__kb__write_journal')
  expect(submitted[0]?.text).toContain('--scope proj')
  expect(submitted[0]?.text).toContain('archive_session')
  expect(submitted[0]?.text).toContain('decisions waiting on me included')
  expect(await band.find({ text: 'closing…' })).toBeDefined()

  // the close calls write_journal: the session reads closed, and work after it shows as new
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(runs).toContainEqual([
    'kb', 'session', 'close', '--id', SID, '--title', 'Mods for kb', '--body-file', `/t/kb-journal-${SID}.md`,
  ])
  expect(await band.find({ text: '✓ closed' })).toBeDefined()
  expect(await band.find({ key: 'kb-close' })).toBeUndefined()
  await $.tool.call({ tool: 'Bash', command: 'git -C /r/kb commit -q -m "[FIX] quiet commit"' })
  expect(await band.find({ text: '1 new since closing' })).toBeDefined()
  expect(await band.find({ key: 'kb-close' })).toBeDefined()
  await band.unmount()
})

const JOURNAL_CLOSE = ['kb', 'session', 'close', '--id', SID, '--title', 'Mods for kb', '--body-file', `/t/kb-journal-${SID}.md`]

test('write_journal opens the record no hook opened, in global for a cwd in no scope, then closes it', async ($, on) => {
  const runs: string[][] = []
  const sessions = { ids: new Set<string>(), scope: null }
  engine(on, runs, [], { list: [], calls: [] }, [], [], sessions)
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  const band = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(runs.filter(argv => argv[1] === 'session')).toEqual([
    JOURNAL_CLOSE,
    ['kb', 'session', 'open', '--id', SID, '--source', 'startup', '--scope', 'global'],
    JOURNAL_CLOSE,
  ])
  expect(sessions.ids.has(SID)).toBe(true)
  expect(await band.find({ text: '✓ closed' })).toBeDefined()
  await band.unmount()
})

test("write_journal opens a missing record in the cwd's own scope", async ($, on) => {
  const runs: string[][] = []
  engine(on, runs, [], { list: [], calls: [] }, [], [], { ids: new Set(), scope: 'proj' })
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(runs.filter(argv => argv[1] === 'session')).toEqual([
    JOURNAL_CLOSE,
    ['kb', 'session', 'open', '--id', SID, '--source', 'startup'],
    JOURNAL_CLOSE,
  ])
})

test('the journal request carries the notes of the record, which the journal replaces', async ($, on) => {
  const runs: string[][] = []
  const prompts: string[] = []
  const body = '**2026-10-07:** moved the first half\n\n**2026-10-08:** left the second half open'
  engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, {}, { body, prompts })
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(prompts.length).toBe(1)
  expect(prompts[0]).toContain(`<notes>\n${body}\n</notes>`)
  expect(runs).toContainEqual(JOURNAL_CLOSE)
})

test('no journal replaces notes that could not be read', async ($, on) => {
  const runs: string[][] = []
  const prompts: string[] = []
  engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, {}, { broken: '{"id": 2, "body": "cut o', prompts })
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(prompts).toEqual([])
  expect(runs.filter(argv => argv[1] === 'session')).toEqual([])
})

test('the journal is written without notes when the session has no record', async ($, on) => {
  const runs: string[][] = []
  const prompts: string[] = []
  engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, {}, { prompts })
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  await $.tool.call({ tool: 'mcp__kb__write_journal' })
  expect(prompts.length).toBe(1)
  expect(prompts[0]).not.toContain('<notes>')
  expect(runs).toContainEqual(JOURNAL_CLOSE)
})

test('open shows the record in the same pane; the legend names the circles', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })

  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ text: '● loud' })).toBeDefined()
  expect(await pane.find({ text: '◉ scream' })).toBeDefined()
  await pane.press({ key: 'open-207' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', '--json', 'show', '207'])
  await pane.unmount()

  for (const surface of ['terminal', 'desktop'] as const) {
    const opened = await $.ui.mount({ ...PANE, surface })
    expect(await opened.find({ text: '[207] part standard' })).toBeDefined()
    expect(await opened.find({ text: 'loud: 30 working days' })).toBeDefined()
    expect(await opened.find({ text: '[592] requests' })).toBeDefined()
    await opened.unmount()
  }
})

test('the journal also counts what the transcript held before the module loaded', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs, [
    { tool_use_id: 'a', tool: 'Write', input: { file_path: '/p/x.md', content: 'x' } },
    { tool_use_id: 'b', tool: 'Bash', input: { command: 'git commit -m x' }, text: '[main 1234567] x' },
  ])
  await $.session.start({ cwd: ROOT, surface: 'terminal', isInteractive: true })
  const band = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect(await band.find({ text: '1 files · 1 commits · 0 PRs · 0 kb writes' })).toBeDefined()
  await band.unmount()
})

test('open and ← today switch the view at once, with no pane operation inside the press', async ($, on) => {
  const runs: string[][] = []
  const panes: Panes = { list: [{ id: 'kb-today', isShown: true }], calls: [] }
  const clock = engine(on, runs, [], panes)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  await clock.advance(0)
  panes.calls.length = 0

  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await pane.press({ key: 'open-207' })
  expect(await pane.find({ text: 'loading [207]…' })).toBeDefined()
  await clock.advance(0)
  expect(await pane.find({ text: '[207] part standard' })).toBeDefined()
  await pane.press({ key: 'node-today' })
  expect(await pane.find({ key: 'kb-head' })).toBeDefined()
  expect(panes.calls).toEqual([])
  await pane.unmount()
})

test("the band's open brings the pane from behind another tab", async ($, on) => {
  const runs: string[][] = []
  const panes: Panes = { list: [{ id: 'kb-today', isShown: false }], calls: [] }
  const clock = engine(on, runs, [], panes)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  await clock.advance(0)
  panes.calls.length = 0
  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await band.press({ key: 'kb-open' })
  expect(panes.calls).toEqual(['close kb-today', 'open kb-today'])
  await band.unmount()
})

const HALF_HOUR = 30 * 60_000

test('every 30 minutes: fetch and sync, then a toast for each open update not toasted yet', async ($, on) => {
  const runs: string[][] = []
  const toasts: string[] = []
  const open: Record<string, unknown>[] = []
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, { open, toasts })
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  // the session start leaves updates to the project's own hook
  expect(runs.some(argv => argv.includes('updates'))).toBe(false)

  await clock.advance(HALF_HOUR - 1)
  expect(runs.some(argv => argv.includes('updates'))).toBe(false)
  await clock.advance(1)
  const sync = runs.findIndex(argv => argv.join(' ') === 'kb sync git --fetch')
  const read = runs.findIndex(argv => argv.join(' ') === 'kb --json updates')
  expect(sync).toBeGreaterThanOrEqual(0)
  expect(read).toBeGreaterThan(sync)
  expect(toasts).toEqual([])

  // a note merged meanwhile: one toast, once
  open.push(UPDATE_A)
  runs.length = 0
  await clock.advance(HALF_HOUR)
  expect(toasts).toEqual(['kb: update [412] Move the dev database to PostgreSQL 18: ask Claude to update'])
  // the band learns of the new loud task at once
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all'])
  await clock.advance(HALF_HOUR)
  expect(toasts.length).toBe(1)

  // a second one: only the new one is toasted
  open.push(UPDATE_B)
  await clock.advance(HALF_HOUR)
  expect(toasts).toEqual([
    'kb: update [412] Move the dev database to PostgreSQL 18: ask Claude to update',
    'kb: update [413] Re-run the project setup: ask Claude to update',
  ])
})

const INCOMING = { id: 2701, from: 'ivan', key: 'ivan:312', scope: 'proj', title: 'Unpin [517]', summary: null, created: '2026-10-07' }

describe('direct tasks', () => {
  test('parsers', async () => {
    expect(parseInbox(JSON.stringify({ date: '2026-10-07', scope: 'proj', inbox: [INCOMING, { title: 'no id' }] }))).toEqual([
      { id: 2701, from: 'ivan', title: 'Unpin [517]', created: '2026-10-07' },
    ])
    expect(parseInbox(JSON.stringify({ error: 'kb server unreachable', inbox: [] }))).toBe(null)
    expect(parseInbox('not json')).toBe(null)
    expect(incomingToast({ id: 2701, from: 'ivan', title: 'Unpin [517]', created: '2026-10-07' })).toBe(
      'kb: task [2701] from ivan: Unpin [517]: ask Claude to do it',
    )
    const sync = {
      done: [300],
      declined: [301],
      withdrawn: [2704],
      changes: [
        { id: 300, key: 'ivan:2701', kind: 'closed', changes: ['done by ivan: unpinned'] },
        { id: 301, key: 'ivan:2702', kind: 'updated', changes: ['declined by ivan: the rule holds'] },
        { id: 2703, key: 'ivan:313', kind: 'new', changes: ['from ivan'] },
        { id: 2704, key: 'ivan:314', kind: 'archived', changes: ['withdrawn by ivan'] },
      ],
    }
    expect(syncToasts(JSON.stringify(sync))).toEqual([
      'kb: sent [300] done by ivan: unpinned',
      'kb: sent [301] declined by ivan: the rule holds',
      'kb: task [2704] withdrawn by ivan',
    ])
    expect(syncToasts(JSON.stringify({ error: 'local mode has no team server' }))).toBe(null)
  })
})

// three rows of `kb --json sent --all`: one with its addressee, one not delivered, one closed here
const SENT = [
  { id: 2661, to: 'ivan', title: 'Unpin [517]', created: '2026-10-05', open: true, state: 'with ivan since 2026-10-05 as [ivan:1034]' },
  { id: 2662, to: 'olga', title: 'Run the setup again', created: '2026-10-06', open: true, state: 'not delivered yet: olga has not synced since (last kb session: 2026-10-01)' },
  { id: 2600, to: 'ivan', title: 'Rotate the key', created: '2026-09-30', open: false, state: 'rotated on the box' },
]

describe('sent tasks', () => {
  test('parsers', async () => {
    expect(parseSent(JSON.stringify({ date: '2026-10-07', scope: 'proj', sent: [...SENT, { title: 'no id' }] }))).toEqual([
      { id: 2661, to: 'ivan', title: 'Unpin [517]', created: '2026-10-05', isOpen: true, state: 'with ivan since 2026-10-05 as [ivan:1034]' },
      { id: 2662, to: 'olga', title: 'Run the setup again', created: '2026-10-06', isOpen: true, state: 'not delivered yet: olga has not synced since (last kb session: 2026-10-01)' },
      { id: 2600, to: 'ivan', title: 'Rotate the key', created: '2026-09-30', isOpen: false, state: 'rotated on the box' },
    ])
    expect(parseSent(JSON.stringify({ error: 'local mode has no team server: no direct tasks', sent: [] }))).toBe(null)
    expect(parseSent('not json')).toBe(null)
    const task = (state: string, isOpen = true) => ({ id: 1, to: 'ivan', title: 't', created: '', isOpen, state })
    expect(
      [
        'with ivan since 2026-10-05 as [ivan:1034]',
        'not delivered yet: ivan has not synced since (last kb session: none yet)',
        'not delivered: ivan is not on the team',
        'declined by ivan: the rule holds',
        'done by ivan: kb sync team closes it here',
      ].map(state => sentColor(task(state))),
    ).toEqual([undefined, 'yellow', 'red', 'red', 'green'])
    // closed here: the note it was closed with, never colored
    expect(sentColor(task('declined by ivan: x', false))).toBe(undefined)
  })
})

test('the band opens the tasks sent to teammates, open ones first and the closed ones folded', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, { sent: SENT })
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  expect(runs).toContainEqual(['kb', '--json', 'sent', '--all'])

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await band.find({ key: 'kb-open-sent' }))?.props.label).toBe('sent (2)')
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await band.press({ key: 'kb-open-sent' })
  expect(await pane.find({ text: 'sent to teammates' })).toBeDefined()
  expect(await pane.find({ text: "2 open · 1 closed · where each stands in its addressee's kb" })).toBeDefined()
  expect(await pane.find({ key: 'sent-2661' })).toBeDefined()
  expect(await pane.find({ text: 'to ivan · sent 2026-10-05 ·' })).toBeDefined()
  expect((await pane.find({ text: /^not delivered yet: olga/ }))?.props.color).toBe('yellow')
  expect(await pane.find({ key: 'task-207' })).toBeUndefined()
  // the closed ones fold under their count
  expect(await pane.find({ key: 'sent-2600' })).toBeUndefined()
  await pane.press({ key: 'sent-closed-toggle' })
  expect(await pane.find({ key: 'sent-2600' })).toBeDefined()

  // open shows the record; back returns to the sent view
  await pane.press({ key: 'sent-open-2661' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', '--json', 'show', '2661'])
  expect((await pane.find({ key: 'node-today' }))?.props.label).toBe('← sent')
  await pane.press({ key: 'node-today' })
  expect(await pane.find({ text: 'sent to teammates' })).toBeDefined()

  // refresh asks kb again; → project goes back to the todo list, whose header leads back here
  runs.length = 0
  await pane.press({ key: 'sent-refresh' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', '--json', 'sent', '--all'])
  await pane.press({ key: 'sent-back' })
  expect(await pane.find({ key: 'task-207' })).toBeDefined()
  await pane.press({ key: 'kb-sent' })
  expect(await pane.find({ key: 'sent-2661' })).toBeDefined()
  await pane.unmount()
  await band.unmount()
})

test('the band opens the inbox: the tasks teammates sent, each with its sender', async ($, on) => {
  const runs: string[][] = []
  const inbox: Record<string, unknown>[] = [INCOMING]
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, { inbox })
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  expect(runs).toContainEqual(['kb', '--json', 'inbox'])

  const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await band.find({ key: 'kb-open-inbox' }))?.props.label).toBe('inbox (1)')
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  await band.press({ key: 'kb-open-inbox' })
  expect(await pane.find({ text: 'inbox: sent to you by teammates' })).toBeDefined()
  expect(await pane.find({ text: '1 open' })).toBeDefined()
  expect(await pane.find({ key: 'inbox-2701' })).toBeDefined()
  expect(await pane.find({ text: 'from ivan · 2026-10-07' })).toBeDefined()
  expect(await pane.find({ key: 'task-207' })).toBeUndefined()

  // open shows the record; back returns to the inbox
  await pane.press({ key: 'inbox-open-2701' })
  await clock.advance(0)
  expect(runs).toContainEqual(['kb', '--json', 'show', '2701'])
  expect((await pane.find({ key: 'node-today' }))?.props.label).toBe('← inbox')
  await pane.press({ key: 'node-today' })
  expect(await pane.find({ key: 'inbox-2701' })).toBeDefined()

  // refresh reads the teammates' kbs first; the task closed meanwhile leaves, the button stays
  inbox.length = 0
  runs.length = 0
  await pane.press({ key: 'inbox-refresh' })
  await clock.advance(0)
  expect(runs.map(argv => argv.join(' ')).slice(0, 2)).toEqual(['kb --json sync team', 'kb --json inbox'])
  expect(await pane.find({ key: 'inbox-2701' })).toBeUndefined()
  expect(await pane.find({ text: 'nothing teammates sent you is open' })).toBeDefined()
  expect((await band.find({ key: 'kb-open-inbox' }))?.props.label).toBe('inbox (0)')

  // → project goes back to the todo list, whose header leads back here
  await pane.press({ key: 'inbox-back' })
  expect(await pane.find({ key: 'task-207' })).toBeDefined()
  await pane.press({ key: 'kb-inbox' })
  expect(await pane.find({ text: 'inbox: sent to you by teammates' })).toBeDefined()
  await pane.unmount()
  await band.unmount()
})

test('a task tracked in Odoo has a link to it, on its card and in its record; another has none', async ($, on) => {
  const runs: string[][] = []
  const clock = engine(on, runs)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  for (const surface of ['terminal', 'desktop'] as const) {
    const pane = await $.ui.mount({ ...PANE, surface })
    // two cards are drawn, and only 282 is an Odoo task
    expect(await pane.find({ key: 'task-207' })).toBeDefined()
    expect(await pane.find({ key: 'task-282' })).toBeDefined()
    const links = await pane.findAll({ type: 'Link' })
    expect(links.map(link => [link.props.href, link.props.label])).toEqual([[ODOO_TASK, 'open in Odoo']])
    await pane.press({ key: 'open-207' })
    await clock.advance(0)
    const shown = await pane.findAll({ type: 'Link' })
    expect(shown.map(link => link.props.href)).toEqual([ODOO_TASK])
    await pane.press({ key: 'node-today' })
    await pane.unmount()
  }
  expect(parseNode(JSON.stringify({ id: 1, odoo_url: null }))?.odooUrl).toBe('')
})

for (const [what, sent, hasTeam] of [
  ['nothing sent', [], true],
  ['no team server', 'local mode has no team server: no direct tasks', false],
] as const) {
  test(`a kb with ${what} shows no sent button`, async ($, on) => {
    const runs: string[][] = []
    engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, {}, { sent: typeof sent === 'string' ? sent : [...sent] })
    await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
    expect(runs).toContainEqual(['kb', '--json', 'sent', '--all'])
    const band = await $.ui.mount({ ...BAND, surface: 'desktop' })
    expect(await band.find({ key: 'kb-open-personal' })).toBeDefined()
    expect(await band.find({ key: 'kb-open-sent' })).toBeUndefined()
    // the inbox has its button with a team server, empty or not
    expect((await band.find({ key: 'kb-open-inbox' }))?.props.label).toBe(hasTeam ? 'inbox (0)' : undefined)
    await band.unmount()
    const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
    expect(await pane.find({ key: 'kb-sent' })).toBeUndefined()
    await pane.unmount()
  })
}

test('every 30 minutes: the team sync, a toast per answered sent task and per new incoming one, once', async ($, on) => {
  const runs: string[][] = []
  const toasts: string[] = []
  const inbox: Record<string, unknown>[] = []
  const team: { sync?: Record<string, unknown>; inbox?: Record<string, unknown>[] } = { inbox }
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, { toasts }, team)
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  // the session start leaves the team to the project's own hook
  expect(runs.some(argv => argv.includes('team'))).toBe(false)

  await clock.advance(HALF_HOUR)
  const updatesAt = runs.findIndex(argv => argv.join(' ') === 'kb --json updates')
  const syncAt = runs.findIndex(argv => argv.join(' ') === 'kb --json sync team')
  const inboxAt = runs.map(argv => argv.join(' ')).lastIndexOf('kb --json inbox')
  expect(syncAt).toBeGreaterThan(updatesAt)
  expect(inboxAt).toBeGreaterThan(syncAt)
  expect(toasts).toEqual([])

  // a task from ivan arrived, and ivan answered one of mine: a toast each
  inbox.push(INCOMING)
  team.sync = {
    done: [300],
    declined: [],
    withdrawn: [],
    changes: [{ id: 300, key: 'ivan:2701', kind: 'closed', changes: ['done by ivan: unpinned'] }],
  }
  runs.length = 0
  await clock.advance(HALF_HOUR)
  expect(toasts).toEqual(['kb: sent [300] done by ivan: unpinned', 'kb: task [2701] from ivan: Unpin [517]: ask Claude to do it'])
  expect(runs).toContainEqual(['kb', '--json', 'next', '--all'])
  expect(runs).toContainEqual(['kb', '--json', 'sent', '--all'])

  // the next run: the task is still open but toasted already, and nothing new was answered
  team.sync = { done: [], declined: [], withdrawn: [], changes: [] }
  await clock.advance(HALF_HOUR)
  expect(toasts.length).toBe(2)
})

test('an update check that fails toasts nothing', async ($, on) => {
  const runs: string[][] = []
  const toasts: string[] = []
  const error = 'kb server kb.example.invalid:5432, database kb_mark: timeout expired'
  const clock = engine(on, runs, [], { list: [], calls: [] }, [], [], undefined, { open: [UPDATE_A], toasts, error })
  await $.session.start({ cwd: ROOT, surface: 'desktop', isInteractive: true })
  await clock.advance(HALF_HOUR)
  expect(runs).toContainEqual(['kb', '--json', 'updates'])
  expect(toasts).toEqual([])
})
