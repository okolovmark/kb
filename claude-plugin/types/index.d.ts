// One row of `kb --json today`.
export type KbTask = {
  id: number
  level: number
  name: string
  reason: string
  title: string
  scope: string
  sched: string
  due: string | null
  // where a task tracked in Odoo opens there; null on any other task
  odoo_url: string | null
}

export type KbToday = {
  date: string
  scope: string
  tasks: KbTask[]
  quiet: number
  noSummary: number
}

// One notice of `kb --json notices show`: a --once task for the user, never on the standup
export type KbNotice = {
  id: number
  scope: string
  title: string
  body: string
}

// One open update of `kb --json updates`: a note of the project's .kb/updates the checkout has not
// pulled yet, or whose steps after the pull are not done
export type KbUpdate = {
  id: number
  title: string
  created: string
  pullOnly: boolean
}

// One open direct task of `kb --json inbox`: a task a teammate sent, loud from its first day
// (docs/adr/0017)
export type KbIncoming = {
  id: number
  from: string
  title: string
  created: string
}

// One direct task of `kb --json sent --all`: a task sent from here to a teammate, and where it stands
// in the addressee's kb (docs/adr/0017)
export type KbSentTask = {
  id: number
  to: string
  title: string
  created: string
  isOpen: boolean
  state: string
}

// `kb --json show <ref>`, as much of it as the node pane draws
export type KbNode = {
  id: number
  kind: string
  scope: string
  title: string
  body: string
  tags: string[]
  sched: string
  due: string | null
  // where a task tracked in Odoo opens there; '' on any other record
  odooUrl: string
  isDone: boolean
  urgency: { level: number; name: string; reason: string } | null
  links: { type: string; direction: string; id: number; title: string }[]
  events: { kind: string; at: string }[]
}

// What the session touched, recorded from the tool calls themselves rather than recalled.
export type Journal = {
  files: string[]
  commits: string[]
  prs: string[]
  kbWrites: string[]
  // a body reached `kb session close` (from the button, the tool, or Claude's own command)
  summarized: boolean
  title: string | null
  // how many facts the last summary covered: the ones after it make the summary stale
  mark: number
  isWriting: boolean
  // close session was pressed and the close prompt is queued or running, until the journal lands
  isClosing: boolean
}

declare module 'claude-code' {
  interface PluginState {
    kb: {
      // the project list: the cwd view's tasks less the personal and global ones; null until kb answered
      today: KbToday | null
      // the personal list: kb's personal view, which carries the global tasks; null until kb answered
      personal: KbToday | null
      // what the pane lists: one of the two task lists, the tasks teammates sent, or the ones sent to them
      list: 'project' | 'personal' | 'inbox' | 'sent'
      // the open direct tasks teammates sent; null until kb answered
      inbox: KbIncoming[] | null
      // the direct tasks sent from here, the closed ones included; null until kb answered, and when kb
      // has no team server
      sent: KbSentTask[] | null
      // whether the sent view lists the closed ones
      showClosed: boolean
      // the notices waiting for a dismiss, drawn above the standup; null until kb answered
      notices: KbNotice[] | null
      // the task whose `done` waits for a yes, and the task (or notice) whose command runs
      armed: number | null
      busy: number | null
      // the record the node pane shows; whether the pane lists the others, the tasks below normal
      node: KbNode | null
      // the record being fetched, shown as loading meanwhile; the record the pane shows (null = the list)
      nodeLoading: number | null
      view: number | null
      showOthers: boolean
      journal: Journal
      // the open updates this session has toasted, by task id: each is toasted once
      toasted: number[]
      // the open direct tasks from teammates this session has toasted, by task id: each once
      toastedIncoming: number[]
    }
  }
}
