import type { AgentStatus, ClassicHookInputs, SessionState } from 'claude-code'

export type Inventory = Required<Pick<ClassicHookInputs['Stop'], 'background_tasks' | 'session_crons'>>
export type Plan = { plan: string, text: string }

const active = new Set(['pending', 'running', 'waiting'])

export function busy(state: SessionState | undefined, draft: string, agents: AgentStatus[],
                     inventory?: Inventory): string | undefined {
  if (!state) return 'session state unavailable'
  if (state.status === 'waiting') return state.waitingFor ?? 'question open'
  if (agents.some(s => active.has(s))) return 'subagent running'
  if (state.status !== 'idle') return 'turn running'
  if (draft !== '') return 'draft in prompt box'
  if (!inventory) return 'wait for a finished turn and its task and cron list'
  for (const task of inventory.background_tasks) {
    if (task.type === 'subagent' || task.type === 'local_agent') return 'subagent running'
    if (/\b(?:rollout|deploy(?:ment)?|sync:all|pr:(?:finish|land)|gh\s+pr\s+merge|git(?=\s))\b/i
      .test([task.type, task.command, task.description].join(' '))) return 'background merge, rollout or Git operation'
  }
}

export function inventoryOf(event: ClassicHookInputs['Stop']): Inventory | undefined {
  const { background_tasks, session_crons } = event
  if (Array.isArray(background_tasks) && Array.isArray(session_crons))
    return { background_tasks, session_crons }
}

export function missing(before: Inventory, after: Inventory) {
  return [
    ...before.background_tasks.filter(t => !after.background_tasks.some(a => a.id === t.id && a.type === t.type))
      .map(t => 'task ' + t.id),
    ...before.session_crons.filter(t => !after.session_crons.some(a => a.id === t.id && a.schedule === t.schedule
      && a.recurring === t.recurring && a.prompt === t.prompt)).map(t => 'cron ' + t.id),
  ]
}

export function growth(baseline: unknown, now: number, minimum: number) {
  if (!Number.isSafeInteger(now) || now < 1) return 'context measurement unavailable'
  if (baseline === undefined) return
  if (typeof baseline !== 'number' || !Number.isSafeInteger(baseline) || baseline < 1)
    return 'first continuation has not finished successfully'
  if (now - baseline < minimum) return 'need ' + (minimum - now + baseline) + ' more context tokens'
}

// What seed stores for the conversation a clear opened: the measurement of a
// person's answer that already finished there, otherwise 'waiting' until the
// first continuation finishes.
export function swapBaseline(answered: number | undefined) {
  return answered !== undefined && Number.isSafeInteger(answered) && answered > 0 ? answered : 'waiting'
}

// PWF phase status and tracked request/issue checkboxes. Ignore code examples,
// ordinary phase checklists and changes to prose such as the Next Step itself.
function records(markdown: string) {
  const phases = new Map<string, boolean>()
  const requests = new Map<string, boolean>()
  let phase = '', tracking = false, fence = ''
  for (const raw of markdown.split(/\r?\n/)) {
    const line = raw.trim()
    const boundary = /^(~~~+|\x60{3,})/.exec(line)?.[1]
    if (boundary) {
      if (!fence) fence = boundary
      else if (boundary.startsWith(fence)) fence = ''
      continue
    }
    if (fence) continue
    if (/^#{1,6}\s/.test(line)) {
      phase = /^###\s+Phase\s+(\d+)\b/i.exec(line)?.[1] ?? ''
      tracking = /^#{1,6}\s+.*\b(requests?|issues?)\b/i.test(line)
      continue
    }
    const status = /^(?:[-*]\s+)?\*\*Status:\*\*\s+(complete|pending|in_progress)\s*$/i.exec(line)
    if (phase && status) phases.set(phase, status[1]?.toLowerCase() === 'complete')
    const box = /^[-*]\s+\[([ xX])\]\s+(.+)$/.exec(line)
    const label = box?.[2] ?? line.replace(/^(?:[-*]|\|)\s+/, '')
    const id = /^(?:\*\*)?(#\d+|REQ[- ]?\d+|R\d+)\b/i.exec(label)?.[1]
    if (id || (tracking && box)) {
      const done = box ? box[1] !== ' ' : /(?:\||:|[-–—])\s*(?:\*\*)?(?:done|complete|closed)(?:\*\*)?\s*(?:\||$)/i.test(line)
      requests.set(id ?? label, done)
    }
  }
  return { phases, requests }
}

export function milestone(previous: Plan | undefined, current: Plan) {
  if (!previous || previous.plan !== current.plan || previous.text === current.text) return false
  const was = records(previous.text)
  const now = records(current.text)
  for (const [key, complete] of now.phases)
    if (complete && was.phases.get(key) === false) return true
  for (const [key, done] of now.requests)
    if (!was.requests.has(key) || (done && !was.requests.get(key))) return true
  return false
}
