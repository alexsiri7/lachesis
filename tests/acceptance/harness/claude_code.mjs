// Stand-in for Claude Code: runs plan-usage hooks against scripted state and calls.
import { pathToFileURL } from 'node:url'

const scenario = JSON.parse(process.argv[3])
const hooks = []
const out = { status: [], written: {}, tools: [], calls: [] }

const { register } = await import(pathToFileURL(process.argv[2]))
register((name, matchOrFn, maybeFn) => {
  const hook = {
    name,
    match: maybeFn ? matchOrFn : undefined,
    fn: maybeFn ?? matchOrFn,
  }
  hooks.push(hook)
  return {
    catch(onError) {
      hook.onError = onError
    },
  }
})

const $ = {
  plugin: { name: 'plan-usage' },
  env: { get: async name => scenario.env?.[name] },
  fs: {
    read: async path => {
      if (!(path in (scenario.files ?? {}))) {
        throw new Error(`missing: ${path}`)
      }
      return scenario.files[path]
    },
    write: async (path, text) => {
      out.written[path] = text
    },
  },
  clock: {
    now: async () => Date.parse(scenario.now),
    every() {},
  },
  session: { usage: async () => scenario.usage },
  tool: {
    register: async tool => {
      out.tools.push(tool.name)
    },
  },
  ui: {
    status: text => {
      out.status.push(text)
    },
  },
}

async function fire(name, event, fallback) {
  const matching = hooks.filter(
    hook => hook.name === name && (!hook.match || hook.match.tool === event.tool),
  )
  const run = index => async ev => {
    if (index === matching.length) return fallback(ev)
    const hook = matching[index]
    try {
      return await hook.fn($, ev, run(index + 1))
    } catch (err) {
      if (!hook.onError) throw err
      return hook.onError($, ev, run(index + 1))
    }
  }
  return run(0)(event)
}

await fire('session.start', {}, () => ({}))
await fire('session.measure', { rateLimits: scenario.usage.rateLimits }, () => ({}))
for (const call of scenario.calls ?? []) {
  const tool = typeof call === 'string' ? call : call.tool
  const input = typeof call === 'string' ? {} : (call.input ?? {})
  out.calls.push(await fire('tool.call', { tool, input }, () => ({ result: 'ran' })))
}

console.log(JSON.stringify(out))
