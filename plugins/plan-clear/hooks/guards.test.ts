import { expect, test } from 'claude-code/testing'
import { busy, growth, milestone, missing, swapBaseline } from './guards'
import type { Inventory } from './guards'

const idle = { status: 'idle' } as const
const task = { id: 't1', type: 'monitor', status: 'running', description: 'watch CI' }
const cron = { id: 'c1', schedule: '0 8 * * *', prompt: 'report', recurring: true }
const inventory: Inventory = { background_tasks: [task], session_crons: [cron] }

test('only an idle prompt with a known inventory is safe', () => {
  expect(busy(idle, '', ['idle', 'completed'], inventory)).toBe(undefined)
  expect(busy(undefined, '', [], inventory)).toBe('session state unavailable')
  expect(busy({ status: 'busy' }, '', [], inventory)).toBe('turn running')
  expect(busy({ status: 'waiting', waitingFor: 'input needed' }, '', [], inventory)).toBe('input needed')
  expect(busy(idle, ' ', [], inventory)).toBe('draft in prompt box')
  expect(busy(idle, '', [], undefined)).toBe('wait for a finished turn and its task and cron list')
  for (const state of ['pending', 'running', 'waiting'] as const)
    expect(busy(idle, '', [state], inventory)).toBe('subagent running')
})

test('active work prevents a clear even when the prompt is quiet', () => {
  const check = (type: string, command: string) =>
    busy(idle, '', [], { ...inventory, background_tasks: [{ ...task, type, command }] })
  expect(check('subagent', '')).toBe('subagent running')
  for (const command of ['gh pr merge', 'git rebase main', 'git push', 'git -C repo rebase main',
    'git -c x=y merge topic', 'mise run pr:finish', 'rollout'])
    expect(check('shell', command)).toBe('background merge, rollout or Git operation')
})

test('compare identity and cron contents on the first finished turn', () => {
  expect(missing(inventory, inventory)).toEqual([])
  expect(missing(inventory, { background_tasks: [], session_crons: [] })).toEqual(['task t1', 'cron c1'])
  const changed = { ...inventory, session_crons: [{ ...cron, prompt: 'different' }] }
  expect(missing(inventory, changed)).toEqual(['cron c1'])
})

test('require measured growth and never loop on an unfinished continuation', () => {
  expect(growth(undefined, 0, 100)).toBe('context measurement unavailable')
  expect(growth(undefined, 50, 100)).toBe(undefined)
  expect(growth(50, 50, 100)).toBe('need 100 more context tokens')
  expect(growth(50, 149, 100)).toBe('need 1 more context tokens')
  expect(growth(50, 150, 100)).toBe(undefined)
  expect(growth('waiting', 99999, 100)).toBe('first continuation has not finished successfully')
})

test('a newly recorded or finished request and a completed phase are milestones', () => {
  const plan = (text: string) => ({ plan: 'work', text })
  const phase = '### Phase 1: Record\n- **Status:** in_progress\n'
  const request = phase + '## Requests\n- [ ] Study this\n'
  expect(milestone(plan(phase), plan(phase.replace('in_progress', 'complete')))).toBe(true)
  expect(milestone(plan(phase), plan(request))).toBe(true)
  expect(milestone(plan(request), plan(request.replace('[ ]', '[x]')))).toBe(true)
  expect(milestone(plan(phase), plan(phase + '- [ ] #1700 New issue'))).toBe(true)
  expect(milestone(plan('| R1 | work | open |'), plan('| R1 | work | done |'))).toBe(true)
  expect(milestone(plan('#12 needs work'), plan('#12 needs work — done'))).toBe(true)
  expect(milestone(plan('#12 needs work'), plan('#12 is not done today'))).toBe(false)
  expect(milestone(undefined, plan(request))).toBe(false)
  expect(milestone(plan(request), plan(request))).toBe(false)
  expect(milestone(plan(phase), { ...plan(request), plan: 'other' })).toBe(false)
  expect(milestone(plan(phase), plan(phase + '- [x] ordinary substep'))).toBe(false)
  expect(milestone(plan(phase), plan(phase + '~~~\n#12 demo\n~~~'))).toBe(false)
})

test('an answer that finished before the seed stays the new baseline', () => {
  // A person's turn can finish in the new conversation before seed stores a
  // baseline. Its measurement stands; otherwise the continuation sets one.
  expect(swapBaseline(40_000)).toBe(40_000)
  expect(growth(swapBaseline(40_000), 65_000, 20_000)).toBe(undefined)
  expect(swapBaseline(undefined)).toBe('waiting')
  expect(swapBaseline(0)).toBe('waiting')
})
