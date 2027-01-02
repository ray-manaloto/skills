import type { On } from 'claude-code'
import { expect, test } from 'claude-code/testing'
import { register } from './register'

// Only the engine can return a successful session.load. Supply its response
// directly to the registered hooks so the test controls when SessionStart runs.
type Hook = (api: object, event: object, next: () => Promise<object>) => Promise<{ text?: string, skip?: string }>

async function swap(during?: 'write' | 'load') {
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
  const fire = (name: string, event: object) => hooks.get(name)!(api, event, async () => ({}))
  const command = (args: string) => fire('command.run', { command: 'plan-clear', args })
  const stop = () => fire('classic.Stop', { session_id: id, background_tasks: [], session_crons: [] })
  const load = async (target: string, event: object) => {
    const result = await hooks.get('session.load')!(api, event, async () => {
      if (during === 'load') await command('cancel')
      return { id: target }
    })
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
    await stop()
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
        if (during === 'write' && key === 'baseline:new' && value === 'waiting') await answer()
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

  await stop()
  await command('')
  await timers.shift()!()
  expect(id).toBe('new')
  return { sessionStart, failStart, command, answer, load, timers, store }
}

for (const [phase, timing] of [
  ['clearing', 'before'], ['clearing', 'during'], ['starting', 'before'], ['starting', 'during'],
]) {
  test('keep an answer in ' + phase + ' ' + timing + ' the baseline write', async () => {
    const { sessionStart, command, answer, timers, store } = await swap(timing === 'during' ? 'write' : undefined)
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

test('cancel while resumed preserves the other baseline and enforces growth in the cleared session', async () => {
  const { failStart, load, answer, command, timers, store } = await swap()
  await failStart()
  store.set('baseline:other', 21_000)
  await load('other', { id: 'other' })
  await answer(70_000)
  await command('cancel')
  await load('new', { id: 'new' })
  await answer(40_000)
  await command('')
  await timers.shift()!()
  expect((await command('status')).text).toBe('plan-clear: need 20000 more context tokens')
  expect(store.get('baseline:other')).toBe(21_000)
  expect(store.get('baseline:new')).toBe(40_000)
  expect(store.get('baseline:old')).toBe(55_000)
})

test('cancel after resuming the original session ends the cycle', async () => {
  const { failStart, load, command, store } = await swap()
  await failStart()
  await load('old', { id: 'old' })
  await command('cancel')
  await load('new', { id: 'new' })
  expect((await command('cancel')).text).toBe('No pending clear.')
  expect(store.get('baseline:new')).toBe('waiting')
  expect(store.get('baseline:old')).toBe(55_000)
})

test('cancel during the guarded load waits for the destination ID', async () => {
  const { command, store } = await swap('load')
  expect((await command('status')).text).toContain('cancelled')
  expect(store.get('baseline:new')).toBe('waiting')
  expect(store.get('baseline:old')).toBe(55_000)
})
