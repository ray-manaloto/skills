import type { On } from 'claude-code'
import { expect, test } from 'claude-code/testing'
import { register } from './register'

// Only the engine can return a successful session.load. Supply its response
// directly to the registered hooks so the test controls when SessionStart runs.
type Hook = (api: object, event: object, next: () => Promise<object>) => Promise<{ text?: string, skip?: string }>

async function swap(duringWrite = false) {
  const hooks = new Map<string, Hook>()
  const on = (name: string, ...args: unknown[]) => {
    hooks.set(name, args.at(-1) as Hook)
    return { catch() {} }
  }
  register(on as On, {})

  let id = 'old'
  let tokens = 55_000
  const timers: (() => Promise<void>)[] = []
  const store = new Map<string, unknown>()
  const fire = (name: string, event: object, result = {}) => hooks.get(name)!(api, event, async () => result)
  const command = (args: string) => fire('command.run', { command: 'plan-clear', args })
  const load = async (target: string, event: object) => {
    const result = await fire('session.load', event, { id: target })
    if (!result.skip) id = target
  }
  const sessionStart = () => fire('classic.SessionStart', { source: 'clear', session_id: id })
  const failStart = async () => {
    const fail = async () => { throw new Error('start failed') }
    await expect(hooks.get('classic.SessionStart')!(api, { source: 'clear', session_id: id }, fail))
      .rejects.toThrow('start failed')
    expect((await command('status')).text).toBe('plan-clear: clearing')
  }
  const answer = async (size = 40_000) => {
    tokens = size
    await fire('prompt.submit', { origin: { kind: 'composer' } })
    await fire('turn.start', {})
    await fire('turn.complete', { reason: 'answer' })
  }
  const api = {
    plugin: { root: '/plugin' },
    session: {
      id: async () => id, root: async () => '/work',
      info: async () => ({ state: { status: 'idle' } }),
      usage: async () => ({ context: { tokens } }),
    },
    clock: { after: (_ms: number, callback: () => Promise<void>) => timers.push(callback) },
    store: {
      get: (key: string) => store.get(key),
      set: async (key: string, value: unknown) => {
        store.set(key, value)
        if (duringWrite && key === 'baseline:new' && value === 'waiting') await answer()
      },
    },
    ui: { status() {}, toast() {}, notify: async () => {} },
    agent: { list: async () => [] },
    prompt: { read: async () => ({ text: '' }) },
    process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({
      state: { plan: 'test' }, git: { action: 'current' }, name: 'facts.json',
    }) }) },
    command: { run: () => load('new', { messages: [] }) },
  }

  await fire('classic.Stop', { session_id: id, background_tasks: [], session_crons: [] })
  await command('')
  await timers.shift()!()
  expect(id).toBe('new')
  return { sessionStart, failStart, command, answer, load, timers, store }
}

for (const [phase, timing] of [
  ['clearing', 'before'], ['clearing', 'during'], ['starting', 'before'], ['starting', 'during'],
]) {
  test('keep an answer in ' + phase + ' ' + timing + ' the baseline write', async () => {
    const { sessionStart, command, answer, timers, store } = await swap(timing === 'during')
    if (phase === 'starting') await sessionStart()
    expect((await command('status')).text).toBe('plan-clear: ' + phase)
    if (timing === 'before') await answer()
    if (phase === 'clearing') await command('cancel')
    else await timers.shift()!()
    expect(store.get('baseline:old')).toBe(55_000)
    expect(store.get('baseline:new')).toBe(40_000)
  })
}

test('a second clear after a failed start waits for its own first answer', async () => {
  const { failStart, answer, load, sessionStart, timers, store } = await swap()
  await failStart()
  await answer(90_000)
  await load('second', { messages: [] })
  await sessionStart()
  await timers.shift()!()
  expect(store.get('baseline:new')).toBe(90_000)
  expect(store.get('baseline:second')).toBe('waiting')
})

for (const [name, event] of [['/resume', { id: 'other' }], ['/clear', { messages: [] }]] as const) {
  test('an answer after a later ' + name + ' does not belong to the guarded swap', async () => {
    const { failStart, answer, load, store, command } = await swap()
    await failStart()
    if (name === '/resume') store.set('baseline:other', 21_000)
    await load('other', event)
    await answer(70_000)
    await load('new', { id: 'new' })
    await command('cancel')
    expect(store.get('baseline:other')).toBe(name === '/resume' ? 21_000 : undefined)
    expect(store.get('baseline:new')).toBe('waiting')
  })
}

test('cancel after two answers preserves the first measurement', async () => {
  const { failStart, answer, command, store } = await swap()
  await failStart()
  await answer(40_000)
  await answer(100_000)
  await command('cancel')
  expect(store.get('baseline:new')).toBe(40_000)
})
