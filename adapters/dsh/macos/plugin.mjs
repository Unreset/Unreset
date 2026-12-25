import { readFileSync } from "node:fs"
import { execFile, spawn, spawnSync } from "node:child_process"
import { randomUUID } from "node:crypto"
import { fileURLToPath } from "node:url"
import { attachRotation } from "./rotation.mjs"

export const name = "memory-core-dsh"
export const inject = ["tools", "agents", "systemPrompt"]
const prompts = JSON.parse(readFileSync(new URL("./prompts.json", import.meta.url), "utf8"))
const bridge = fileURLToPath(new URL("./bridge.py", import.meta.url))
const oldChat = "该对话属于原角色，请重启应用并开启新对话。 / This conversation belongs to the previous role. Restart the app and start a new conversation."
function switchAllowed(session, config) {
  if (config.role_switch_at == null) return true
  if (!session || session.inheritedEventCount > 0 || session.seq < 1) return false
  const first = session.eventAt(0)
  return Number.isFinite(new Date(first?.time).valueOf()) &&
    new Date(first.time).valueOf() >= Number(config.role_switch_at) * 1000
}

function ledgerEnv(config) {
  const env = {...process.env}
  if (config.role_ledger_id) env.UNRESET_DSH_LEDGER_ID = config.role_ledger_id
  else delete env.UNRESET_DSH_LEDGER_ID
  return env
}

function callCore(config, operation, args, native, signal) {
  const input = JSON.stringify({ args, native, receipt: config.receipt })
  return new Promise((resolve, reject) => {
    const child = execFile(config.python, ["-IB", bridge, config.role, operation],
      { signal, env: ledgerEnv(config), windowsHide: true, encoding: "utf8", timeout: ["tools","pressure_policy","opening","review_turn_reconcile"].includes(operation) ? 15000 : 0, maxBuffer: 8 * 1024 * 1024 },
      (error, stdout, stderr) => {
        if (error) return reject(new Error(stderr.trim().slice(0, 1000) || error.message))
        try { resolve(JSON.parse(stdout)) } catch (parseError) { reject(parseError) }
      })
    child.stdin.on("error", error => { if (error.code !== "EPIPE") reject(error) })
    child.stdin.end(input)
  })
}

export function original(event) {
  const message = event?.type === "assistant/message" ? event.data?.message : event?.data
  const user = event?.type === "user/message" && message?.source?.kind === "user"
  const assistant = event?.type === "assistant/message" && message?.source?.kind === "model"
  if ((!user && !assistant) || typeof message?.id !== "string") return
  if (!Array.isArray(message.content) || !Number.isFinite(new Date(event.time).valueOf()) ||
      message.content.some(block => !block || (block.type === "text" && typeof block.text !== "string"))) return
  const text = message.content.filter(block => block.type === "text").map(block => block.text).join("\n")
  if (text) return { id: message.id, role: user ? "user" : "assistant", text, time: new Date(event.time).toISOString() }
}

function nativeSnapshot(session, through = session.seq - 1) {
  const messages = [], gapSeqs = []
  let idleTurn = false
  for (let i = session.inheritedEventCount; i <= through; i++) {
    const event = session.eventAt(i)
    if (!event) { gapSeqs.push(i); continue }
    if (event.type === "turn/start") idleTurn = false
    if (event.type === "user/message" && event.data?.source?.kind === "memory-core-idle") idleTurn = true
    if (event.type === "user/message" && event.data?.source?.kind === "user") idleTurn = false
    if (idleTurn) continue
    const message = event.type === "assistant/message" ? event.data?.message : event.data
    const user = event.type === "user/message" && message?.source?.kind === "user"
    if (!user && !(event.type === "assistant/message" && message?.source?.kind === "model")) continue
    const row = original(event)
    const blocks = Array.isArray(message.content) ? message.content : []
    const media = blocks.filter(block=>["image","file","audio","video"].includes(block?.type))
    if (media.length || (!row && (user || !Array.isArray(message.content) ||
        blocks.some(block=>!block || block.type === "text")))) gapSeqs.push(i)
    if (row) messages.push({ seq:i, message_uid:"dsh:" + session.id + ":" + row.id,
      role:row.role, timestamp:Date.parse(row.time)/1000, content:row.text,
      ...(media.length ? {attachment_count:media.length,attachment_types:media.map(block=>block.type)} : {}) })
    else if (media.length && typeof message.id === "string" && Number.isFinite(new Date(event.time).valueOf()))
      messages.push({seq:i,message_uid:"dsh:"+session.id+":"+message.id, role:user?"user":"assistant",
        timestamp:Date.parse(event.time)/1000,content:"",attachment_count:media.length,attachment_types:media.map(block=>block.type)})
  }
  return {messages,gapSeqs}
}

async function withRotationLease(config, scope, fn) {
  const child = spawn(config.python, ["-IB", bridge, config.role, "hold_rotation"],
    { env: ledgerEnv(config), windowsHide:true, stdio:["pipe","pipe","pipe"] })
  const exit = new Promise((done, fail) => { child.once("error",fail); child.once("close",done) })
  child.stdin.on("error", () => {})
  child.stderr.resume()
  child.stdin.write(JSON.stringify({scope}) + "\n")
  try {
    let response = ""
    for await (const chunk of child.stdout) {
      response += chunk
      if (response.includes("\n")) return response.trim()==="locked" ? await fn() : undefined
    }
  } finally { child.stdin.end(); await exit }
}

function terminalTurn(turn) {
  if (!Number.isSafeInteger(turn) || turn < 1) throw new Error("Invalid native DSH turn")
  return "native-" + turn
}

function currentTurn(session) {
  for (let i = session.seq - 1; i >= session.inheritedEventCount; i--) {
    const event = session.eventAt(i)
    if (event?.type === "turn/start") return terminalTurn(event.data.turn)
    if (event?.type === "turn/end") break
  }
  throw new Error("A live native DSH turn is required")
}

function turnOutcome(event) {
  const reason = event.data.reason?.kind
  const outcome = reason === "completed" ? "normal" :
    ["aborted", "interrupted", "error"].includes(reason) ? "interrupted" : "unknown"
  return { terminalTurn: terminalTurn(event.data.turn), outcome }
}

function reviewBatch(session) {
  for (let i = session.seq - 1; i >= session.inheritedEventCount; i--) {
    const event = session.eventAt(i)
    if (event?.type === "user/message" && event.data?.source?.kind === "user" &&
        typeof event.data.id === "string" && event.data.id) return event.data.id
  }
  throw new Error("A native user turn in this session is required")
}

const residentSection = "memory-core-resident-files"

function isResidentSnapshot(event) {
  if (event?.type !== "user/message" || event.data.source?.kind !== name ||
      event.data.source.form !== "snapshot") return false
  if (event.data.source.sections?.some(section => section.name === residentSection)) return true
  // Earlier adapters logged the full opening and recall together.
  const text = event.data.content[0]?.text
  return text?.startsWith("SOUL\n") || text?.startsWith("## SOUL.md\n")
}

function openingMessage(text, section) {
  return {
    id: randomUUID(), role: "user", source: { kind: name, form: "snapshot", sections: [{ name: section, text }] },
    content: [{ type: "text", text }]
  }
}

function scanOpening(session, state) {
  for (; state.next < session.seq; state.next++) {
    const event = session.eventAt(state.next)
    if (isResidentSnapshot(event)) state.loadedAt = state.next
    if (event?.type === "user/message" && event.data.source?.kind === "user") state.owner = true
    if (event?.type === "compaction/end" && !Object.hasOwn(event.data, "error")) {
      const { compactionId, sourceCommandId } = event.data
      const summary = session.eventAt(state.next - 2)
      const replacement = session.eventAt(state.next - 1)
      if (summary?.type !== "compaction/summary" || summary.data.compactionId !== compactionId ||
          replacement?.type !== "user/message" || replacement.data.source?.compactionId !== compactionId ||
          replacement.surfaceOp?.op !== "replace") continue
      if (sourceCommandId) state.command = { id: sourceCommandId, end: state.next }
      else state.compactedAt = state.next
    }
    if (event?.type === "command/done" && event.data.commandId === state.command?.id) {
      if (event.data.kind === "success") state.compactedAt = Math.max(state.compactedAt, state.command.end)
      state.command = undefined
    }
  }
  return state
}

export async function apply(ctx, config) {
  let specifications
  try {
    specifications = await callCore(config, "tools", {}, {})
    if (!Array.isArray(specifications)) throw new Error("Invalid memory tools response")
  } catch (error) {
    console.error("[memory-core-dsh] memory service unavailable; chat remains available")
    return
  }
  const reviewEnabled = specifications.some(spec => spec.name === "prepare")
  const reviewSessions = new WeakMap()
  function flushTerminals(session) {
    const tracked = reviewSessions.get(session)
    if (!tracked) return
    for (const [turn, terminal] of tracked) {
      if (!terminal) continue
      // DSH may exit after the synchronous turn/end callback.
      const recorded = spawnSync(config.python, ["-IB", bridge, config.role, "review_turn_end"], {
        input: JSON.stringify({ native: { scope: "dsh:" + session.id, ...terminal } }),
        env: ledgerEnv(config), windowsHide: true, encoding: "utf8", timeout: 12000
      })
      if (recorded.status === 0) tracked.delete(turn)
      else console.error("[memory-core-dsh] review terminal signal unavailable")
    }
  }
  if (reviewEnabled) {
    ctx.on("session/event", (session, event) => {
      if (event.type !== "turn/end" || !switchAllowed(session, config)) return
      try {
        const terminal = turnOutcome(event)
        const tracked = reviewSessions.get(session)
        if (tracked?.has(terminal.terminalTurn)) tracked.set(terminal.terminalTurn, terminal)
        flushTerminals(session)
      } catch (error) { console.error("[memory-core-dsh] terminal signal unavailable") }
    })
    ctx.systemPrompt.section({
      name: "memory-core-review", order: 1500, interpolate: false,
      text: prompts.review
    })
    if (config.watermark || config.idle) {
      try {
        const settings = await callCore(config, "pressure_policy", {}, {})
        settings.watermark = config.watermark === true
        if (!config.idle) settings.idleSeconds = 0
        if (settings.idleSeconds > 0) {
          const { watchIdle } = await import("./idle.mjs")
          watchIdle(ctx, settings.idleSeconds, config.role, nativeSnapshot,
            (op, args, native, signal) => callCore(config, op, args, native, signal), prompts,
            (scope, fn) => withRotationLease(config, scope, fn), config.role_switch_at == null ? undefined : session => switchAllowed(session, config))
        }
        attachRotation(ctx, settings, prompts, nativeSnapshot,
          (op, args, native, signal) => callCore(config, op, args, native, signal),
          (scope, fn) => withRotationLease(config, scope, fn), session => switchAllowed(session, config))
      } catch (error) {
        console.error("[memory-core-dsh] automatic review unavailable; chat remains available")
      }
    }
  }
  for (const spec of specifications) {
    ctx.tools.register({
      name: "memory_" + spec.name, description: spec.description, parameters: spec.inputSchema,
      output: { schema: { type: "string" }, render: (_, text) => [{ type: "text", text }] },
      async execute(args, exec) {
        const session = exec.agent?.session
        if (!session?.id || !exec.callId) throw new Error("Native DSH session and call identity required")
        if (!switchAllowed(session, config)) throw new Error(oldChat)
        if (spec.name === "archive_sources") {
          if (!Number.isSafeInteger(args.through) || args.through < session.inheritedEventCount || args.through >= session.seq)
            throw new Error("Cutoff is outside this native session")
          return JSON.stringify({session:session.id, through:args.through, ...nativeSnapshot(session,args.through)})
        }
        const native = { scope: "dsh:" + session.id, call: exec.callId }
        if (["prepare","source","submit","status"].includes(spec.name)) {
          native.turn = spec.name === "status" ? "" : reviewBatch(session)
          if (["prepare", "submit"].includes(spec.name)) {
            native.terminalTurn = currentTurn(session)
            if (!reviewSessions.has(session)) reviewSessions.set(session, new Map())
            reviewSessions.get(session).set(native.terminalTurn, null)
          }
          if (spec.name === "prepare") Object.assign(native,nativeSnapshot(session))
        }
        const result = await callCore(config, spec.name, args, native, exec.signal)
        if (args.finish_turn && result.display && ["submit","prepare"].includes(spec.name)) exec.concludeTurn()
        return typeof result === "string" ? result : JSON.stringify(result)
      }
    })
  }
  const readsResidentFiles = specifications.some(spec => spec.name === "read_hot_memory")
  const openings = new WeakMap()
  function openingState(session) {
    if (!openings.has(session)) openings.set(session, {
      next: session.inheritedEventCount, loadedAt: -1, compactedAt: -1, owner: false
    })
    return scanOpening(session, openings.get(session))
  }

  async function readResidentFiles(signal) {
    try {
      const text = await callCore(config, "opening", {}, { bootstrap: true }, signal)
      signal.throwIfAborted()
      return openingMessage(text, residentSection)
    } catch (error) {
      if (!signal.aborted) console.error("[memory-core-dsh] resident memory temporarily unavailable")
      return undefined
    }
  }

  const requestListeners = new Map()
  function watchRequests(agent) {
    if (requestListeners.has(agent)) return
    // Web presets mount compaction per agent. Install the outer listener
    // after the preset mounts, so next() includes model-switch compaction.
    // Overflow retries enter this hook again without agent/pre-step.
    const dispose = agent.ctx.on("agent/request", async ({ agent: subject, turn, step, signal }, next) => {
      const request = await next()
      try {
        if (subject !== agent) return request
        const session = agent.session
        if (signal.aborted || !session.surface.nodes.length || !switchAllowed(session, config)) return request
        const state = openingState(session)
        if (!state.owner || (state.loadedAt >= 0 && state.loadedAt >= state.compactedAt)) return request
  
        const message = await readResidentFiles(signal)
        if (!message) return request
        const old = session.surface.nodes.filter(seq => isResidentSnapshot(session.eventAt(seq)))
        const replace = seq => ({
          surfaceOp: { op: "replace", startSeq: seq, endSeq: seq }, sourceEventSeqs: [seq]
        })
        // Retained tails and older resumed sessions can still carry full snapshots.
        // Empty system entries project to no model message.
        for (const seq of old.slice(0, -1)) session.append("system/message", {
          turn, step, message: { id: randomUUID(), role: "system", content: [] }
        }, replace(seq))
        const retained = old.at(-1)
        session.append("user/message", message, retained === undefined ?
          { surfaceOp: "append" } : replace(retained))
        return request
      } catch (error) {
        if (!signal.aborted) console.error("[memory-core-dsh] resident injection unavailable")
        return request
      }
    }, { prepend: true })
    requestListeners.set(agent, dispose)
  }
  ctx.on("agent/disposed", ({ agent }) => {
    requestListeners.get(agent)?.()
    requestListeners.delete(agent)
  })
  ctx.effect(() => () => {
    for (const dispose of requestListeners.values()) dispose()
    requestListeners.clear()
  })

  ctx.on("agent/pre-step", async ({ agent, step, signal }, next) => {
    const decision = await next()
    try {
      if (decision.kind === "reject" || signal.aborted) return decision
      if (readsResidentFiles) watchRequests(agent)
      if (step !== 1) return decision
      if (!switchAllowed(agent.session, config)) return {...decision, messages:[...decision.messages, openingMessage(oldChat, name)]}
      if (reviewEnabled) flushTerminals(agent.session)
      const owner = decision.messages.filter(message => message.source?.kind === "user").at(-1)
      if (!owner) return decision
      const query = owner.content.filter(block => block.type === "text").map(block => block.text).join("\n")
      const session = agent.session
      if (readsResidentFiles) openingState(session).owner = true
      if (reviewEnabled && !reviewSessions.has(agent.session)) {
        const session = agent.session, events = []
        const tracked = new Map()
        reviewSessions.set(session, tracked)
        for (let i = session.inheritedEventCount; i < session.seq; i++) {
          const event = session.eventAt(i)
          if (event?.type === "turn/end") events.push(turnOutcome(event))
        }
        if (events.length) {
          try {
            await callCore(config, "review_turn_reconcile", {}, { scope: "dsh:" + session.id, events }, signal)
          } catch (error) {
            if (!tracked.size) reviewSessions.delete(session)
            if (!signal.aborted) console.error("[memory-core-dsh] review terminal reconciliation unavailable")
          }
        }
      }
      const messages = [...decision.messages]
      // The loop must establish its system head before admitting the first
      // resident snapshot to a new surface.
      if (readsResidentFiles && !session.surface.nodes.length) {
        const resident = await readResidentFiles(signal)
        if (resident) messages.push(resident)
      }
      if (!query.trim()) return { ...decision, messages }
      try {
        const text = await callCore(config, "opening", { query }, {}, signal)
        if (text) messages.push(openingMessage(text, name))
      } catch (error) {
        if (!signal.aborted) console.error("[memory-core-dsh] opening:", error.message)
      }
      return { ...decision, messages }
    } catch (error) {
      if (!signal.aborted) console.error("[memory-core-dsh] memory pre-step unavailable")
      return decision
    }
  }, { prepend: true })
}
