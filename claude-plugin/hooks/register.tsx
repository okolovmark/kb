import { atom, read, update } from 'claude-code'
import type { EngineInterface, ProcessRunResult, Register } from 'claude-code'

import type { Journal, KbIncoming, KbNotice, KbSentTask, KbTask } from '../types'
import {
  EMPTY_JOURNAL,
  closePrompt,
  commitDirOf,
  factCount,
  factsOf,
  isEmpty,
  journalPrompt,
  mergeFacts,
  parseJournalReply,
  recordBody,
  sinceSummary,
} from './journal'
import { parseNode } from './node'
import {
  LEVELS,
  countByLevel,
  levelStyle,
  noticesLabel,
  parseNotices,
  parseToday,
  plusDays,
  projectTasks,
} from './today'
import { incomingToast, parseInbox, parseSent, sentColor, syncToasts } from './team'
import { parseUpdates, updateToast } from './updates'

const PANE = 'kb-today'
// the band row's and the pane's name: it lists tasks alone, not the notes and sessions kb also holds
const TITLE = 'my todo'
// The two lists, a band button each: the cwd scope's own tasks, and kb's personal view, which carries
// the global tasks. `args` go after `kb --json next --all`.
const LISTS = {
  project: { label: 'project', args: [] },
  personal: { label: 'personal + global', args: ['--scope', 'personal'] },
} as const
type ListId = keyof typeof LISTS
const LIST_IDS = ['project', 'personal'] as const
// what the pane lists: a task list, the tasks teammates sent (`kb inbox`), or the ones sent to them
// (`kb sent --all`)
type PaneList = ListId | 'inbox' | 'sent'
// the notices block's header and the band's count of it
const NOTICE = { glyph: '✉', color: 'suggestion' } as const
const ODOO_LABEL = 'open in Odoo'
const REFRESH_MS = 5 * 60_000
// how often a session fetches the project's default branch for new update notes, and reads the
// team's kbs for direct tasks
const UPDATES_MS = 30 * 60_000
const JOURNALS_KEPT = 30
const WIDE = 110

type Verb = 'done' | 'snooze' | 'week' | 'skip'
type Target = { id: number; sched: string }

const today = atom({ plugin: 'kb', key: 'today' } as const, null)
const personal = atom({ plugin: 'kb', key: 'personal' } as const, null)
const list = atom({ plugin: 'kb', key: 'list' } as const, 'project')
const notices = atom({ plugin: 'kb', key: 'notices' } as const, null)
const armed = atom({ plugin: 'kb', key: 'armed' } as const, null)
const busy = atom({ plugin: 'kb', key: 'busy' } as const, null)
const node = atom({ plugin: 'kb', key: 'node' } as const, null)
const nodeLoading = atom({ plugin: 'kb', key: 'nodeLoading' } as const, null)
const view = atom({ plugin: 'kb', key: 'view' } as const, null)
const showOthers = atom({ plugin: 'kb', key: 'showOthers' } as const, false)
const inbox = atom({ plugin: 'kb', key: 'inbox' } as const, null)
const sent = atom({ plugin: 'kb', key: 'sent' } as const, null)
const showClosed = atom({ plugin: 'kb', key: 'showClosed' } as const, false)
const journal = atom({ plugin: 'kb', key: 'journal' } as const, EMPTY_JOURNAL)
const toasted = atom({ plugin: 'kb', key: 'toasted' } as const, [])
const toastedIncoming = atom({ plugin: 'kb', key: 'toastedIncoming' } as const, [])

// kb resolves its scope from the working directory, so it runs in the session's project root
async function kb($: EngineInterface, args: readonly string[]): Promise<ProcessRunResult> {
  return $.process.run(['kb', ...args], { cwd: await $.session.root(), timeoutMs: 60_000 })
}

function failure(run: ProcessRunResult): string {
  return (run.stderr.trim() || run.stdout.trim()).split('\n')[0]?.slice(0, 160) ?? ''
}

// the standup, the notices, which kb keeps off the standup, and the direct tasks both ways
async function refreshToday($: EngineInterface): Promise<void> {
  await Promise.all([refreshStandup($), refreshNotices($), refreshInbox($), refreshSent($)])
}

// the open tasks teammates sent, as the last team sync left them; null when kb did not answer, and the
// list then stays as it was
async function refreshInbox($: EngineInterface): Promise<KbIncoming[] | null> {
  try {
    const run = await kb($, ['--json', 'inbox'])
    const parsed = run.exitCode === 0 ? parseInbox(run.stdout) : null
    if (parsed === null) $.ui.log(`kb: no inbox: ${failure(run)}`, { to: 'debug' })
    else await update($, inbox, () => parsed)
    return parsed
  } catch (error) {
    $.ui.log(`kb: no inbox: ${String(error)}`, { to: 'debug' })
    return null
  }
}

// The inbox has its button wherever tasks can arrive, empty or not: with a team server, which is where
// `kb sent` answers. Local mode has neither button.
function hasInbox(tasks: readonly KbIncoming[] | null, sentTasks: readonly KbSentTask[] | null): boolean {
  return tasks !== null && (tasks.length > 0 || sentTasks !== null)
}

// `kb sent --all` reads each addressee's kb itself, so its states are live without a team sync; a kb
// without a team server answers with an error, and the band then shows no sent button
async function refreshSent($: EngineInterface): Promise<void> {
  try {
    const run = await kb($, ['--json', 'sent', '--all'])
    const parsed = run.exitCode === 0 ? parseSent(run.stdout) : null
    if (parsed === null) $.ui.log(`kb: no sent tasks: ${failure(run)}`, { to: 'debug' })
    await update($, sent, () => parsed)
  } catch (error) {
    $.ui.log(`kb: no sent tasks: ${String(error)}`, { to: 'debug' })
  }
}

async function refreshStandup($: EngineInterface): Promise<void> {
  await Promise.all(LIST_IDS.map(id => refreshList($, id)))
}

async function refreshList($: EngineInterface, id: ListId): Promise<void> {
  try {
    // `next --all` is every open task, silent ones included; it writes no shown events
    const run = await kb($, ['--json', 'next', '--all', ...LISTS[id].args])
    const parsed = run.exitCode === 0 ? parseToday(run.stdout) : null
    if (parsed === null) {
      $.ui.log(`kb: no ${id} list: ${failure(run)}`, { to: 'debug' })
      return
    }
    if (id === 'project') await update($, today, () => projectTasks(parsed))
    else await update($, personal, () => parsed)
  } catch (error) {
    $.ui.log(`kb: no ${id} list: ${String(error)}`, { to: 'debug' })
  }
}

async function refreshNotices($: EngineInterface): Promise<void> {
  try {
    // `show` only prints them: a notice closes on its dismiss alone
    const run = await kb($, ['--json', 'notices', 'show'])
    const parsed = run.exitCode === 0 ? parseNotices(run.stdout) : null
    if (parsed === null) {
      $.ui.log(`kb: no notices: ${failure(run)}`, { to: 'debug' })
      return
    }
    await update($, notices, () => parsed)
  } catch (error) {
    $.ui.log(`kb: no notices: ${String(error)}`, { to: 'debug' })
  }
}

// Update notes merged while the session runs: `kb sync git --fetch` fetches the default branch and
// turns a new note into a loud task (and closes the ones HEAD holds), then a toast names each open
// update this session has not toasted yet. A failure goes to the debug log, as a refresh's does.
async function checkUpdates($: EngineInterface): Promise<void> {
  try {
    const synced = await kb($, ['sync', 'git', '--fetch'])
    if (synced.exitCode !== 0) $.ui.log(`kb: sync git failed: ${failure(synced)}`, { to: 'debug' })
    const run = await kb($, ['--json', 'updates'])
    const open = run.exitCode === 0 ? parseUpdates(run.stdout) : null
    if (open === null) {
      $.ui.log(`kb: no updates: ${failure(run)}`, { to: 'debug' })
      return
    }
    const seen = await read($, toasted)
    const fresh = open.filter(found => !seen.includes(found.id))
    if (fresh.length === 0) return
    await update($, toasted, ids => [...ids, ...fresh.map(found => found.id)])
    for (const found of fresh) $.ui.toast(updateToast(found))
    // the band counts the new loud task
    await refreshToday($)
  } catch (error) {
    $.ui.log(`kb: no updates: ${String(error)}`, { to: 'debug' })
  }
}

// Direct tasks while the session runs (docs/adr/0017): `kb sync team` copies the tasks teammates sent
// and closes or flags the ones sent from here; a toast names each sent task a teammate answered and
// each incoming one its sender withdrew in this sync, and each open incoming task this session has not
// toasted yet. A failure goes to the debug log.
async function checkTeam($: EngineInterface): Promise<void> {
  try {
    const synced = await kb($, ['--json', 'sync', 'team'])
    const answered = synced.exitCode === 0 ? syncToasts(synced.stdout) : null
    if (answered === null) $.ui.log(`kb: sync team failed: ${failure(synced)}`, { to: 'debug' })
    for (const line of answered ?? []) $.ui.toast(line)
    const open = await refreshInbox($)
    if (open === null) return
    const seen = await read($, toastedIncoming)
    const fresh = open.filter(found => !seen.includes(found.id))
    // a sent task a teammate answered changed its state
    if ((answered ?? []).length > 0) await refreshSent($)
    if (fresh.length === 0 && (answered ?? []).length === 0) return
    await update($, toastedIncoming, ids => [...ids, ...fresh.map(found => found.id)])
    for (const found of fresh) $.ui.toast(incomingToast(found))
    // the band counts the new loud task, or the one a decline made loud
    await refreshToday($)
  } catch (error) {
    $.ui.log(`kb: no inbox: ${String(error)}`, { to: 'debug' })
  }
}

// A press runs under the 10 s hook budget, and a render hook's $ in its closure does not stop that
// clock while kb or the model answers: such work runs from a timer, and the press returns at once.
function soon($: EngineInterface, work: () => Promise<unknown>): void {
  $.clock.after(0, () => void work().catch(error => $.ui.toast(`kb: ${String(error)}`)))
}

// close session: the full close, done by Claude on the person's press; the band says closing until the
// journal lands. Not awaited, so the press returns while the session is still busy.
async function requestClose($: EngineInterface): Promise<void> {
  await update($, journal, j => ({ ...j, isClosing: true }))
  const scope = (await read($, today))?.scope ?? ''
  void $.prompt.submit({ text: closePrompt(scope, await $.session.id()), asUser: true })
}

// $.ui.open on a pane already open only retitles it: one open behind another tab is closed and opened
// again, which brings it to the front
async function showPane($: EngineInterface, id: string, title: string): Promise<void> {
  const open = (await $.ui.panes()).find(pane => pane.id === id)
  if (open !== undefined && !open.isShown) await $.ui.close({ id })
  await $.ui.open({ id, title })
}

// a band button and /kb: the pane in front, on that list
async function openPane($: EngineInterface, id: PaneList): Promise<void> {
  await update($, list, () => id)
  await update($, view, () => null)
  await showPane($, PANE, TITLE)
}

// One pane, two views. Opening a record or going back is a state change the pane redraws on at once:
// a pane operation (open, close, panes) inside a press waited on the surface the press itself held,
// which took two clicks or ran out the press's 10 s.
async function backToToday($: EngineInterface): Promise<void> {
  await update($, view, () => null)
}

async function openNode($: EngineInterface, id: number): Promise<void> {
  await update($, nodeLoading, () => id)
  await update($, view, () => id)
  soon($, () => fetchNode($, id))
}

async function fetchNode($: EngineInterface, id: number): Promise<void> {
  try {
    const run = await kb($, ['--json', 'show', String(id)])
    const shown = run.exitCode === 0 ? parseNode(run.stdout) : null
    if (shown === null) {
      $.ui.toast(`kb show ${id} failed: ${failure(run)}`)
      return
    }
    await update($, node, () => shown)
  } finally {
    await update($, nodeLoading, () => null)
  }
}

async function act($: EngineInterface, task: Target, verb: Verb): Promise<void> {
  const date = (await read($, today))?.date ?? ''
  const id = String(task.id)
  const args =
    verb === 'done'
      ? ['done', id]
      : verb === 'skip'
        ? ['skip', id]
        : verb === 'week' && date !== ''
          ? ['snooze', id, plusDays(date, 7)]
          : ['snooze', id]
  await update($, armed, () => null)
  await update($, busy, () => task.id)
  try {
    const run = await kb($, args)
    $.ui.toast(run.exitCode === 0 ? `kb ${args.join(' ')}` : `kb ${args[0]} [${id}] failed: ${failure(run)}`)
    await refreshToday($)
    if ((await read($, node))?.id === task.id) await fetchNode($, task.id)
  } finally {
    await update($, busy, () => null)
  }
}

async function dismiss($: EngineInterface, id: number): Promise<void> {
  await update($, busy, () => id)
  try {
    const run = await kb($, ['notices', 'dismiss', String(id)])
    $.ui.toast(run.exitCode === 0 ? `kb notices dismiss ${id}` : `kb notices dismiss [${id}] failed: ${failure(run)}`)
    await refreshToday($)
  } finally {
    await update($, busy, () => null)
  }
}

// the commit a `git commit -q` made, which printed nothing to read it from
async function quietCommit($: EngineInterface, command: string): Promise<string[]> {
  const dir = commitDirOf(command, await $.session.cwd())
  if (dir === null) return []
  const run = await $.process.run(['git', '-C', dir, 'log', '-1', '--format=%h %s'], { timeoutMs: 5000 })
  const line = run.stdout.trim()
  return run.exitCode === 0 && line !== '' ? [`${line} (${dir.split('/').filter(Boolean).at(-1) ?? dir})`] : []
}

async function record($: EngineInterface, change: (current: Journal) => Journal): Promise<void> {
  await update($, journal, current => change(current))
  await $.store.set(`journal:${await $.session.id()}`, { ...(await read($, journal)), isWriting: false })
}

// The stored journal, then everything the transcript already holds: work done before this module
// loaded (a first load mid-session, a reload, a resume) counts as well.
async function restoreJournal($: EngineInterface): Promise<void> {
  const saved = await $.store.get(`journal:${await $.session.id()}`)
  if (saved !== undefined) {
    // a close that was running when the module last unloaded is not running now
    const stored = { ...EMPTY_JOURNAL, ...(saved as Journal), isClosing: false }
    // a journal stored before `mark` existed: its summary covered what it held then
    const hasMark = typeof (saved as { mark?: unknown }).mark === 'number'
    await update($, journal, () => (stored.summarized && !hasMark ? { ...stored, mark: factCount(stored) } : stored))
  }
  const keys = (await $.store.keys()).filter(key => key.startsWith('journal:'))
  for (const key of keys.slice(0, Math.max(0, keys.length - JOURNALS_KEPT))) await $.store.delete(key)

  const root = await $.session.root()
  const messages = await $.session.messages()
  const uses = messages.flatMap(message => message.toolUses)
  // a stored journal already knows its summary and what it covered; the replay only adds facts
  const isStored = saved !== undefined
  await record($, current =>
    uses.reduce((j, use) => {
      const facts = factsOf({ ...use, tool: String(use.tool) }, root)
      return mergeFacts(j, isStored ? { ...facts, isSummary: false } : facts)
    }, current),
  )
}

// kb's exit for a path in no scope (`kb scope which`)
const EXIT_NO_SCOPE = 3

// The session record comes from the project's SessionStart hook, so a session whose cwd has none (the
// kb repo, a session another session started there) reaches the close with no record. The journal
// then opens it, in the cwd's scope or in global when the cwd is in no scope, and closes it after.
async function closeSession($: EngineInterface, sid: string, args: readonly string[]): Promise<ProcessRunResult> {
  const root = await $.session.root()
  const options = { cwd: root, env: { KB_SESSION: sid }, timeoutMs: 60_000 }
  const close = () => $.process.run(['kb', 'session', 'close', '--id', sid, ...args], options)
  const closed = await close()
  if (closed.exitCode === 0 || !failure(closed).includes(`no session ${sid}`)) return closed
  const which = await $.process.run(['kb', 'scope', 'which', root], { timeoutMs: 10_000 })
  const scope = which.exitCode === EXIT_NO_SCOPE ? ['--scope', 'global'] : []
  const opened = await $.process.run(['kb', 'session', 'open', '--id', sid, '--source', 'startup', ...scope], options)
  return opened.exitCode === 0 ? await close() : opened
}

// What the session's record holds before the journal replaces it, '' without a record; `error` when kb
// could not give it.
async function sessionNotes($: EngineInterface, sid: string): Promise<{ notes: string } | { error: string }> {
  const options = { cwd: await $.session.root(), env: { KB_SESSION: sid }, timeoutMs: 60_000 }
  const run = await $.process.run(['kb', '--json', 'session', 'current'], options)
  if (run.exitCode !== 0) return failure(run).includes('no open session') ? { notes: '' } : { error: failure(run) }
  const notes = recordBody(run.stdout)
  return notes === null ? { error: 'the answer of kb is not the record' } : { notes }
}

// One request over this session's own transcript (prompt-cached) and the notes its record holds, then
// `kb session close` with the body.
async function writeJournal($: EngineInterface): Promise<string> {
  const current = await read($, journal)
  if (current.isWriting) return 'kb: the journal is already being written.'
  await update($, journal, j => ({ ...j, isWriting: true }))
  try {
    const sid = await $.session.id()
    const held = await sessionNotes($, sid)
    if ('error' in held) return `kb: no journal written, the notes it replaces could not be read: ${held.error}`
    const reply = await $.model.fork({ prompt: journalPrompt(current, held.notes) })
    if (!reply.isAnswered) return `kb: no journal written (${reply.reason}).`
    const { title, body } = parseJournalReply(reply.text)
    if (title === '' || body === '') return `kb: no journal written: the reply had no title or body.\n\n${reply.text}`

    const file = `${(await $.env.get('TMPDIR')) ?? '/tmp'}/kb-journal-${sid}.md`
    await $.fs.write(file, `${body}\n`)
    const run = await closeSession($, sid, ['--title', title, '--body-file', file])
    if (run.exitCode !== 0) return `kb: session close failed: ${failure(run)}`
    await record($, j => ({ ...j, summarized: true, isClosing: false, title, mark: factCount(current) }))
    return `kb: session journal written.\n\n${title}\n\n${body}`
  } finally {
    await update($, journal, j => ({ ...j, isWriting: false }))
  }
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await $.command.register({
      name: 'kb',
      description: "Open kb's standup pane (notices with dismiss, today's tasks with done/snooze)",
    })
    await $.command.register({
      name: 'journal',
      description: "Write this session's kb journal from the transcript and the files, commits and PRs it touched",
    })
    await $.tool.register({
      name: 'write_journal',
      description:
        "Writes this session's kb journal (title + Intent/Tags/Files touched/Done/Decisions/Open threads) and closes the kb session record with it. The files, commits, PRs and kb writes come from the tool calls the harness recorded, not from memory. Call it when the user signals the session is over, instead of writing `kb session close --body-file` by hand. Returns the title and body written.",
      inputSchema: { type: 'object', properties: {} },
    })
    await restoreJournal($)
    await refreshToday($)
    // a loud task opens the pane on the list that holds it, the project's first
    const lists = { project: await read($, today), personal: await read($, personal) }
    for (const id of LIST_IDS) {
      const loaded = lists[id]
      if (loaded !== null && countByLevel(loaded.tasks).loud > 0) {
        void openPane($, id)
        break
      }
    }
    $.clock.every(REFRESH_MS, () => void refreshToday($))
    $.clock.every(UPDATES_MS, () => void checkUpdates($).then(() => checkTeam($)))
    return started
  })

  on('command.run', { command: 'kb' }, async ($, e) => {
    const id = Number(e.args.trim())
    if (Number.isInteger(id) && id > 0) {
      await openNode($, id)
      await showPane($, PANE, TITLE)
      return { text: `kb: [${id}] opened.` }
    }
    await refreshToday($)
    await openPane($, 'project')
    return { text: 'kb: standup pane opened.' }
  })

  on('command.run', { command: 'journal' }, async $ => ({ text: await writeJournal($) }))

  on('tool.call', { tool: 'mcp__kb__write_journal' }, async $ => ({ result: await writeJournal($) }))

  // the journal's facts: what the tools did, including inside subagents
  on('tool.call', async ($, e, next) => {
    const ran = await next(e)
    if (ran.deny !== undefined || ran.isError === true) return ran
    const input = e as unknown as Record<string, unknown>
    const facts = factsOf({ tool: String(e.tool), input, text: ran.text }, await $.session.root())
    if (String(e.tool) === 'Bash' && typeof input.command === 'string' && facts.commits.length === 0) {
      facts.commits.push(...(await quietCommit($, input.command)))
    }
    if (!isEmpty(facts)) {
      await record($, j => mergeFacts(j, facts))
      if (facts.kbWrites.length > 0) await refreshToday($)
    }
    return ran
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const below = await next(e)
    if (e.props.hasSurvey) return below
    const { Box, Button, Text } = $.ui.resolve(e)
    const data = await read($, today)
    const own = await read($, personal)
    const incoming = await read($, inbox)
    const sentTasks = await read($, sent)
    const waiting = (await read($, notices))?.length ?? 0
    const j = await read($, journal)
    // the counts are the project list's; the personal button carries its own
    const counts = data === null ? null : countByLevel(data.tasks)

    return (
      <Box flexDirection="column" rowGap="sm">
        {below}
        {counts !== null && (
          <Box key="kb-today-row" flexDirection="row" columnGap={1} alignItems="center">
            <Text dimColor>{TITLE}</Text>
            {waiting > 0 && <Text color={NOTICE.color}>{noticesLabel(waiting)}</Text>}
            {counts.loud > 0 && <Text color="red">{`${counts.loud} loud`}</Text>}
            <Text color="yellow">{`${counts.normal} normal`}</Text>
            {counts.due > 0 && <Text bold>{`${counts.due} due`}</Text>}
            <Text dimColor>{`${counts.others} others`}</Text>
            {(data?.noSummary ?? 0) > 0 && <Text color="yellow">{`${data?.noSummary} without summary`}</Text>}
            <Button key="kb-open" label={LISTS.project.label} onPress={() => openPane($, 'project')} />
            {own !== null && (
              <Button
                key="kb-open-personal"
                label={`${LISTS.personal.label} (${own.tasks.length})`}
                onPress={() => openPane($, 'personal')}
              />
            )}
            {hasInbox(incoming, sentTasks) && (
              <Button key="kb-open-inbox" label={`inbox (${incoming?.length ?? 0})`} onPress={() => openPane($, 'inbox')} />
            )}
            {sentTasks !== null && sentTasks.length > 0 && (
              <Button
                key="kb-open-sent"
                label={`sent (${sentTasks.filter(task => task.isOpen).length})`}
                onPress={() => openPane($, 'sent')}
              />
            )}
          </Box>
        )}
        <Box key="kb-session-row" flexDirection="row" columnGap={1} alignItems="center">
          <Text dimColor>session</Text>
          {!j.summarized && <Text color="yellow">not closed</Text>}
          {!j.summarized && (
            <Text dimColor>{`${j.files.length} files · ${j.commits.length} commits · ${j.prs.length} PRs · ${j.kbWrites.length} kb writes`}</Text>
          )}
          {j.summarized && (
            <Text color="green">{sinceSummary(j) > 0 ? 'closed' : '✓ closed'}</Text>
          )}
          {sinceSummary(j) > 0 && <Text color="yellow">{`${sinceSummary(j)} new since closing`}</Text>}
          {(!j.summarized || sinceSummary(j) > 0) &&
            (j.isClosing || j.isWriting ? (
              <Text dimColor>closing…</Text>
            ) : (
              <Button key="kb-close" label="close session" onPress={() => requestClose($)} />
            ))}
        </Box>
      </Box>
    )
  })

  // the list view: a record view takes the pane while one is open, the inbox and the sent view while
  // either is the list
  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const listId = await read($, list)
    if ((await read($, view)) !== null || listId === 'inbox' || listId === 'sent') return next(e)
    const { Box, Button, Link, Text } = $.ui.resolve(e)
    const otherId: ListId = listId === 'project' ? 'personal' : 'project'
    const lists = { project: await read($, today), personal: await read($, personal) }
    const data = lists[listId]
    const waiting = (await read($, notices)) ?? []
    const armedId = await read($, armed)
    const busyId = await read($, busy)
    const isOthersShown = await read($, showOthers)
    const incoming = await read($, inbox)
    const sentTasks = await read($, sent)
    if (data === null) return <Text dimColor>kb: no standup (kb on PATH? the kb server reachable: kb status)</Text>
    const counts = countByLevel(data.tasks)
    // a CSS surface draws a bordered Box as a rounded card; the terminal would spend two rows on it
    const hasCards = e.surface !== 'terminal'

    const controls = (task: Target) =>
      busyId === task.id ? (
        <Text dimColor>working…</Text>
      ) : armedId === task.id ? (
        <Box flexDirection="row" columnGap={1} alignItems="center">
          <Text color="yellow">{`close [${task.id}]?`}</Text>
          <Button key={`yes-${task.id}`} label="yes, close" onPress={() => soon($, () => act($, task, 'done'))} />
          <Button key={`no-${task.id}`} label="no" onPress={() => update($, armed, () => null)} />
        </Box>
      ) : (
        <Box flexDirection="row" columnGap={1} alignItems="center">
          <Button key={`open-${task.id}`} label="open" onPress={() => openNode($, task.id)} />
          <Button key={`done-${task.id}`} label="done" onPress={() => update($, armed, () => task.id)} />
          <Button key={`snooze-${task.id}`} label="snooze" onPress={() => soon($, () => act($, task, 'snooze'))} />
          <Button key={`week-${task.id}`} label="+7d" onPress={() => soon($, () => act($, task, 'week'))} />
          {task.sched === 'window' && (
            <Button key={`skip-${task.id}`} label="skip" onPress={() => soon($, () => act($, task, 'skip'))} />
          )}
        </Box>
      )

    const card = (task: KbTask) => (
      <Box
        key={`task-${task.id}`}
        flexDirection="column"
        rowGap={hasCards ? 1 : 0}
        borderStyle={hasCards ? 'round' : undefined}
        borderDimColor={hasCards ? true : undefined}
      >
        <Box flexDirection="row" columnGap={1}>
          <Text dimColor>{`[${task.id}]`}</Text>
          <Text>{task.title}</Text>
        </Box>
        <Box flexDirection="row" columnGap={2} rowGap={1} justifyContent="space-between" alignItems="center" flexWrap="wrap">
          <Text dimColor={task.due === null} color={task.due !== null ? 'yellow' : undefined}>
            {task.reason}
          </Text>
          <Box flexDirection="row" columnGap={1} alignItems="center">
            {task.odoo_url && <Link href={task.odoo_url} label={ODOO_LABEL} />}
            {controls(task)}
          </Box>
        </Box>
      </Box>
    )

    // the body whole, a row per line so every surface keeps its breaks; a blank line stays a row
    const noticeCard = (notice: KbNotice) => (
      <Box
        key={`notice-${notice.id}`}
        flexDirection="column"
        rowGap={hasCards ? 1 : 0}
        borderStyle={hasCards ? 'round' : undefined}
        borderDimColor={hasCards ? true : undefined}
      >
        <Box flexDirection="row" columnGap={2} rowGap={1} justifyContent="space-between" alignItems="center" flexWrap="wrap">
          <Box flexDirection="row" columnGap={1}>
            <Text dimColor>{`[${notice.id}]`}</Text>
            <Text bold>{notice.title}</Text>
          </Box>
          {busyId === notice.id ? (
            <Text dimColor>working…</Text>
          ) : (
            <Button key={`dismiss-${notice.id}`} label="dismiss" onPress={() => soon($, () => dismiss($, notice.id))} />
          )}
        </Box>
        {notice.body !== '' && (
          <Box flexDirection="column">
            {notice.body.split('\n').map(line => (
              <Text>{line === '' ? ' ' : line}</Text>
            ))}
          </Box>
        )}
      </Box>
    )

    const groups = LEVELS.map(style => ({ style, tasks: data.tasks.filter(task => levelStyle(task.level) === style) }))

    return (
      <Box flexDirection="column" rowGap={1}>
        <Box key="kb-head" flexDirection="row" columnGap={1} justifyContent="space-between" alignItems="center">
          <Box flexDirection="column">
            <Text bold>{`${TITLE} ${data.date}`}</Text>
            <Text dimColor>{`${listId === 'project' ? data.scope : LISTS.personal.label} · ${data.tasks.length - counts.others} on the standup · ${counts.others} others`}</Text>
          </Box>
          <Box flexDirection="row" columnGap={1} alignItems="center">
            <Button key="kb-switch" label={`→ ${LISTS[otherId].label}`} onPress={() => update($, list, () => otherId)} />
            {hasInbox(incoming, sentTasks) && (
              <Button key="kb-inbox" label="→ inbox" onPress={() => update($, list, () => 'inbox')} />
            )}
            {sentTasks !== null && sentTasks.length > 0 && (
              <Button key="kb-sent" label="→ sent" onPress={() => update($, list, () => 'sent')} />
            )}
            <Button key="kb-refresh" label="refresh" onPress={() => soon($, () => refreshToday($))} />
          </Box>
        </Box>
        {waiting.length > 0 && (
          <Box key="kb-notices" flexDirection="column" rowGap={1}>
            <Box flexDirection="row" columnGap={1} alignItems="center">
              <Text bold color={NOTICE.color}>{`${NOTICE.glyph} notices`}</Text>
              <Text dimColor>{`${waiting.length}`}</Text>
            </Box>
            {waiting.map(noticeCard)}
          </Box>
        )}
        <Box key="kb-legend" flexDirection="row" columnGap={2} flexWrap="wrap">
          {LEVELS.map(style => (
            <Text color={style.color}>{`${style.glyph} ${style.name}`}</Text>
          ))}
          <Text dimColor>kb urgency, from age or deadline; others = every open task below normal, folded below</Text>
          <Text color="yellow">yellow line: has a due date (T-n = days left)</Text>
        </Box>
        {groups
          .filter(group => group.tasks.length > 0)
          .map(group => (
            <Box key={`group-${group.style.name}`} flexDirection="column" rowGap={1}>
              <Box flexDirection="row" columnGap={1} marginTop={1} alignItems="center">
                <Text bold color={group.style.color}>{`${group.style.glyph} ${group.style.name}`}</Text>
                <Text dimColor>{`${group.tasks.length}`}</Text>
                {group.style.level === 0 && (
                  <Button
                    key="kb-others"
                    label={isOthersShown ? 'hide' : 'show'}
                    onPress={() => update($, showOthers, shown => !shown)}
                  />
                )}
              </Box>
              {(group.style.level > 0 || isOthersShown) && group.tasks.map(card)}
            </Box>
          ))}
      </Box>
    )
  })

  // the inbox view: the open direct tasks teammates sent; done and snooze are in the record it opens
  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    if ((await read($, view)) !== null || (await read($, list)) !== 'inbox') return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    const tasks = await read($, inbox)
    const hasCards = e.surface !== 'terminal'

    const card = (task: KbIncoming) => (
      <Box
        key={`inbox-${task.id}`}
        flexDirection="column"
        rowGap={hasCards ? 1 : 0}
        borderStyle={hasCards ? 'round' : undefined}
        borderDimColor={hasCards ? true : undefined}
      >
        <Box flexDirection="row" columnGap={1}>
          <Text dimColor>{`[${task.id}]`}</Text>
          <Text>{task.title}</Text>
        </Box>
        <Box flexDirection="row" columnGap={2} rowGap={1} justifyContent="space-between" alignItems="center" flexWrap="wrap">
          <Text dimColor>{task.created !== '' ? `from ${task.from} · ${task.created}` : `from ${task.from}`}</Text>
          <Button key={`inbox-open-${task.id}`} label="open" onPress={() => openNode($, task.id)} />
        </Box>
      </Box>
    )

    return (
      <Box flexDirection="column" rowGap={1}>
        <Box key="inbox-head" flexDirection="row" columnGap={1} justifyContent="space-between" alignItems="center">
          <Box flexDirection="column">
            <Text bold>inbox: sent to you by teammates</Text>
            <Text dimColor>{tasks === null ? 'kb answered no inbox: kb status' : `${tasks.length} open`}</Text>
          </Box>
          <Box flexDirection="row" columnGap={1} alignItems="center">
            <Button key="inbox-back" label="→ project" onPress={() => update($, list, () => 'project')} />
            <Button key="inbox-refresh" label="refresh" onPress={() => soon($, () => checkTeam($))} />
          </Box>
        </Box>
        {tasks?.length === 0 && <Text dimColor>nothing teammates sent you is open</Text>}
        {(tasks ?? []).map(card)}
      </Box>
    )
  })

  // the sent view: the direct tasks sent from here, each with where it stands in its addressee's kb
  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    if ((await read($, view)) !== null || (await read($, list)) !== 'sent') return next(e)
    const { Box, Button, Text } = $.ui.resolve(e)
    const tasks = await read($, sent)
    const isClosedShown = await read($, showClosed)
    const head = (counts: string) => (
      <Box key="sent-head" flexDirection="row" columnGap={1} justifyContent="space-between" alignItems="center">
        <Box flexDirection="column">
          <Text bold>sent to teammates</Text>
          <Text dimColor>{counts}</Text>
        </Box>
        <Box flexDirection="row" columnGap={1} alignItems="center">
          <Button key="sent-back" label="→ project" onPress={() => update($, list, () => 'project')} />
          <Button key="sent-refresh" label="refresh" onPress={() => soon($, () => refreshSent($))} />
        </Box>
      </Box>
    )
    if (tasks === null) {
      return (
        <Box flexDirection="column" rowGap={1}>
          {head('kb answered no sent tasks')}
          <Text dimColor>kb sent needs the team server: kb status</Text>
        </Box>
      )
    }
    const open = tasks.filter(task => task.isOpen)
    const closed = tasks.filter(task => !task.isOpen)
    const hasCards = e.surface !== 'terminal'

    const card = (task: KbSentTask) => (
      <Box
        key={`sent-${task.id}`}
        flexDirection="column"
        rowGap={hasCards ? 1 : 0}
        borderStyle={hasCards ? 'round' : undefined}
        borderDimColor={hasCards ? true : undefined}
      >
        <Box flexDirection="row" columnGap={1}>
          <Text dimColor>{`[${task.id}]`}</Text>
          <Text dimColor={!task.isOpen}>{task.title}</Text>
        </Box>
        <Box flexDirection="row" columnGap={2} rowGap={1} justifyContent="space-between" alignItems="center" flexWrap="wrap">
          <Box flexDirection="row" columnGap={1} flexWrap="wrap">
            <Text dimColor>{task.created !== '' ? `to ${task.to} · sent ${task.created} ·` : `to ${task.to} ·`}</Text>
            <Text color={sentColor(task)} dimColor={!task.isOpen}>
              {task.state}
            </Text>
          </Box>
          <Button key={`sent-open-${task.id}`} label="open" onPress={() => openNode($, task.id)} />
        </Box>
      </Box>
    )

    return (
      <Box flexDirection="column" rowGap={1}>
        {head(`${open.length} open · ${closed.length} closed · where each stands in its addressee's kb`)}
        {open.length === 0 && <Text dimColor>nothing you sent is open</Text>}
        {open.map(card)}
        {closed.length > 0 && (
          <Box key="sent-closed" flexDirection="column" rowGap={1}>
            <Box flexDirection="row" columnGap={1} marginTop={1} alignItems="center">
              <Text bold dimColor>
                closed
              </Text>
              <Text dimColor>{`${closed.length}`}</Text>
              <Button
                key="sent-closed-toggle"
                label={isClosedShown ? 'hide' : 'show'}
                onPress={() => update($, showClosed, shown => !shown)}
              />
            </Box>
            {isClosedShown && closed.map(card)}
          </Box>
        )}
      </Box>
    )
  })

  // the record view
  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const viewing = await read($, view)
    if (viewing === null) return next(e)
    const { Box, Button, Link, Markdown, Text } = $.ui.resolve(e)
    const shown = await read($, node)
    const loading = await read($, nodeLoading)
    const armedId = await read($, armed)
    const from = await read($, list)
    const back = (
      <Button key="node-today" label={from === 'inbox' || from === 'sent' ? `← ${from}` : '← today'} onPress={() => backToToday($)} />
    )
    if (shown?.id !== viewing) {
      return (
        <Box flexDirection="column" rowGap={1}>
          {back}
          <Text dimColor>{loading === viewing ? `loading [${viewing}]…` : `kb: [${viewing}] could not be read`}</Text>
        </Box>
      )
    }
    const hasCards = e.surface !== 'terminal'

    const style = shown.urgency === null ? null : levelStyle(shown.urgency.level)
    const isOpenTask = shown.kind === 'task' && !shown.isDone
    const meta = [
      shown.kind,
      shown.scope,
      shown.tags.length > 0 ? shown.tags.map(tag => `#${tag}`).join(' ') : '',
      shown.sched !== '' ? `sched ${shown.sched}` : '',
      shown.due !== null ? `due ${shown.due}` : '',
      shown.isDone ? 'done' : '',
    ].filter(part => part !== '')

    return (
      <Box flexDirection="column" rowGap={1}>
        <Box key="node-actions" flexDirection="row" columnGap={1} flexWrap="wrap" alignItems="center">
          {back}
          {isOpenTask &&
            (armedId === shown.id ? (
              <Box flexDirection="row" columnGap={1} alignItems="center">
                <Text color="yellow">{`close [${shown.id}]?`}</Text>
                <Button key="node-yes" label="yes, close" onPress={() => soon($, () => act($, shown, 'done'))} />
                <Button key="node-no" label="no" onPress={() => update($, armed, () => null)} />
              </Box>
            ) : (
              <Box flexDirection="row" columnGap={1}>
                <Button key="node-done" label="done" onPress={() => update($, armed, () => shown.id)} />
                <Button key="node-snooze" label="snooze" onPress={() => soon($, () => act($, shown, 'snooze'))} />
                <Button key="node-week" label="+7d" onPress={() => soon($, () => act($, shown, 'week'))} />
              </Box>
            ))}
          {shown.odooUrl !== '' && <Link href={shown.odooUrl} label={ODOO_LABEL} />}
        </Box>
        <Box key="node-head" flexDirection="column">
          <Box flexDirection="row" columnGap={1}>
            {style !== null && <Text color={style.color}>{style.glyph}</Text>}
            <Text bold>{`[${shown.id}] ${shown.title}`}</Text>
          </Box>
          <Text dimColor>{meta.join(' · ')}</Text>
          {shown.urgency !== null && (
            <Text color={style?.color}>{`${shown.urgency.name}: ${shown.urgency.reason}`}</Text>
          )}
        </Box>
        <Box
          key="node-body"
          flexDirection="column"
          borderStyle={hasCards ? 'round' : undefined}
          borderDimColor={hasCards ? true : undefined}
        >
          <Markdown key="node-markdown" text={shown.body === '' ? '_no body_' : shown.body} />
        </Box>
        {shown.links.length > 0 && (
          <Box key="node-links" flexDirection="column" rowGap={1}>
            <Text bold>{`Links · ${shown.links.length}`}</Text>
            {shown.links.map(link => (
              <Box flexDirection="row" columnGap={1} alignItems="center">
                <Button key={`link-${link.id}`} label="open" onPress={() => openNode($, link.id)} />
                <Text dimColor>{`${link.type} ${link.direction}`}</Text>
                <Text>{`[${link.id}] ${link.title}`}</Text>
              </Box>
            ))}
          </Box>
        )}
        {shown.events.length > 0 && (
          <Box key="node-events" flexDirection="column">
            <Text bold>Events</Text>
            {shown.events.map(event => (
              <Text dimColor>{`${event.at}  ${event.kind}`}</Text>
            ))}
          </Box>
        )}
      </Box>
    )
  })
}
