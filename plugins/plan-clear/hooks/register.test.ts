import type { On } from 'claude-code'
import { expect, test } from 'claude-code/testing'
import { register } from './register'

// Only the engine can return a successful session.load. Supply its response
// directly to the registered hooks so the test controls when SessionStart runs.
type Hook = (api: object, event: object, next: () => Promise<object>) => Promise<{ text?: string, skip?: string }>

for (const [phase, timing] of [
  ['clearing', 'before'], ['clearing', 'during'], ['starting', 'before'], ['starting', 'during'],
]) {
  test('keep an answer in ' + phase + ' ' + timing + ' the baseline write', async () => {
    const hooks = new Map<string, Hook>()
    const on = (name: string, ...args: unknown[]) => {
      hooks.set(name, args.at(-1) as Hook)
      return { catch() {} }
    }
    register(on as On, {})

    let id = 'old'
    const timers: (() => Promise<void>)[] = []
    const store = new Map<string, unknown>()
    const fire = (name: string, event: object, result = {}) => hooks.get(name)!(api, event, async () => result)
    const command = (args: string) => fire('command.run', { command: 'plan-clear', args })
    const answer = async () => {
      await fire('prompt.submit', { origin: { kind: 'composer' } })
      await fire('turn.start', {})
      await fire('turn.complete', { reason: 'answer' })
    }
    const api = {
      plugin: { root: '/plugin' },
      session: {
        id: async () => id, root: async () => '/work',
        info: async () => ({ state: { status: 'idle' } }),
        usage: async () => ({ context: { tokens: id === 'old' ? 55_000 : 40_000 } }),
      },
      clock: { after: (_ms: number, callback: () => Promise<void>) => timers.push(callback) },
      store: {
        get: (key: string) => store.get(key),
        set: async (key: string, value: unknown) => {
          store.set(key, value)
          if (timing === 'during' && key === 'baseline:new' && value === 'waiting') await answer()
        },
      },
      ui: { status() {}, toast() {}, notify: async () => {} },
      agent: { list: async () => [] },
      prompt: { read: async () => ({ text: '' }) },
      process: { run: async () => ({ exitCode: 0, stdout: JSON.stringify({
        state: { plan: 'test' }, git: { action: 'current' }, name: 'facts.json',
      }) }) },
      command: { run: async () => {
        const result = await fire('session.load', { messages: [] }, { id: 'new' })
        if (!result.skip) id = 'new'
      } },
    }

    await fire('classic.Stop', { session_id: id, background_tasks: [], session_crons: [] })
    await command('')
    await timers.shift()!()
    if (phase === 'starting') await fire('classic.SessionStart', { source: 'clear', session_id: id })
    expect((await command('status')).text).toBe('plan-clear: ' + phase)
    if (timing === 'before') await answer()
    if (phase === 'clearing') await command('cancel')
    else await timers.shift()!()
    expect(store.get('baseline:old')).toBe(55_000)
    expect(store.get('baseline:new')).toBe(40_000)
  })
}
