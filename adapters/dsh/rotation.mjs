// Native DSH measurements, same-agent review steering, and durable checkpoint reconciliation.
import { randomUUID } from "node:crypto"

function notice(text) {
  return { id:randomUUID(), role:"user", source:{kind:"memory-core-watermark", form:"snapshot",
    sections:[{ name:"memory-core-watermark", text }]}, content:[{type:"text",text}] }
}

function range(session, measurement, retain) {
  const nodes = measurement.nodes
  const first = session.eventAt(nodes[0]?.seq)?.type === "system/message" ? 1 : 0
  let tail = nodes.length, kept = 0
  while (tail > first && (kept < retain || tail === nodes.length)) kept += nodes[--tail].tokens
  let outstanding = 0, end = null
  for (let i = first; i < tail; i++) {
    const ev = session.eventAt(nodes[i].seq)
    if (ev.type === "assistant/message") outstanding += ev.data.message.content.filter(b=>b.type==="tool-call").length
    if (ev.type === "tool/result") outstanding--
    if (outstanding < 0) throw new Error("Native tool-pair balance is invalid")
    if (!outstanding) end = nodes[i].seq
  }
  return {start:end === null ? null : nodes[first].seq, end}
}

async function measure(ctx, agent, settings, signal) {
  const meter = ctx.get("tokenMeter"), engine = ctx.get("compaction")
  const header = agent.session.requestHeader(), route = agent.session.requestContext()
  const base = engine?.config
  if (!meter || !base?.auto || !header || !route || route.provider !== header.config.provider || route.model !== header.config.model) return
  const match = base.modelPolicies.find(p => p.provider === route.provider && p.model === route.model)
  const target = {...base,...match}
  const window = route.contextWindow
  const cap = header.config.maxTokens ?? (await ctx.get("llm").resolveModelInfo(route.provider,route.model,signal)).defaultMaxTokens ?? 0
  const limit = Math.floor(Math.min(window * target.thresholdRatio, window - cap - target.headroomTokens))
  const early = Math.ceil(Math.min(window * settings.early, limit * settings.native))
  if (!Number.isSafeInteger(early) || early <= 0 || early > limit) return
  const retain = match?.retainTokens ?? (match?.retainRatio !== undefined ?
    Math.floor((window-cap)*match.retainRatio) : base.retainTokens ?? Math.floor((window-cap)*base.retainRatio))
  const value = meter.measure(agent.session,header)
  return {before:value.totalTokens, window, limit, early, ...(value.totalTokens >= early ?
    range(agent.session,value,retain) : {start:null,end:null})}
}

function checkpoint(session, cycle) {
  const summaries = new Set()
  for (let i = cycle.through_seq+1; i < session.seq; i++) {
    const ev = session.eventAt(i), d = ev?.data
    if (ev?.type === "compaction/summary" && d.shadowedSeqs.includes(cycle.span_end)) {
      const next = session.eventAt(i+1)
      if (next?.type === "user/message" && next.data.source?.compactionId === d.compactionId) summaries.add(d.compactionId)
    }
    if (ev?.type === "compaction/end" && !d.error && summaries.has(d.compactionId)) return d.compactionId
  }
}

export function attachRotation(ctx, settings, prompts, snapshot, call, withLease, sessionAllowed = () => true) {
  const states = new WeakMap()
  async function tick({agent,turn,step,signal,messages:proposed}) {
    const session = agent.session, scope = "dsh:" + session.id
    if (!sessionAllowed(session)) return
    const state = states.get(session) ?? {}
    states.set(session,state)
    const native = {scope,turn:"native-" + turn,call:"watermark:" + session.seq,through:session.seq-1}
    if (proposed?.some(m => m.source?.kind === "memory-core-idle")) state.idleTurn = turn
    if (state.idleTurn === turn) return
    const sample = settings.watermark ? await measure(ctx,agent,settings,signal) : null
    const high = sample && sample.before >= sample.early && sample.start !== null
    if (state.loaded && !state.active && (!high || state.lastChecked === session.seq)) return
    state.lastChecked = session.seq
    if (high) {
      native.sample = sample
      Object.assign(native,snapshot(session))
    }
    let row = await call("rotation_observe",{},native,signal)
    if (row.need_snapshot) {
      Object.assign(native,snapshot(session))
      row = await call("rotation_observe",{},native,signal)
    }
    state.loaded = true
    state.active = !!row.boundary
    if (!state.active) return
    if (row.state === "ready") {
      if (state.failedTurn === turn) return
      await withLease(scope, async () => {
        // Re-read after taking the process-death-safe lease. Another CLI may have finished.
        row = await call("rotation_status",{},native,signal)
        if (row.state !== "ready") { state.active = false; return }
        const rows = snapshot(session).messages
        if (!rows.some(m => m.message_uid === row.source_uid)) throw new Error("Reserved native session source unavailable")
        try {
          if (row.kind === "idle") {
            await call("rotation_seal",{boundary:row.boundary,checkpoint:null,after:sample?.before??null,detail:"idle_review_complete"},native,signal)
            state.active = false
            return
          }
          const id = checkpoint(session,row)
          if (!id) return // Native compaction chooses when to run.
          await ctx.get("sessions").flush(session)
          const after = ctx.get("tokenMeter").measure(session).totalTokens
          await call("rotation_seal",{boundary:row.boundary,checkpoint:id,after,detail:"recovered_native_checkpoint"},native,signal)
          state.active = false
        } catch(error) {
          state.failedTurn = turn
          if (!signal.aborted) await call("rotation_failure",{boundary:row.boundary,detail:error.message},native,signal)
          throw error
        }
      })
      return
    }
    const offerKey = turn + ":" + (row.resolve_first ?? row.batch)
    if (row.need_snapshot || state.notified === offerKey) return
    state.notified = offerKey
    if (row.source_gaps) return notice(prompts.gaps)
    if (row.resolve_first) return notice(prompts.prior.replace("{batch}", () => row.resolve_first))
    const message = row.kind === "idle" ? prompts.idle : prompts.pressure
    return notice(message.replace("{batch}", () => row.batch))
  }
  async function safeTick(payload) {
    try { return await tick(payload) } catch(error) {
      if (!payload.signal.aborted) console.error("[memory-core-dsh] automatic review:",error.message)
    }
  }
  ctx.on("agent/pre-step", async (payload,next) => {
    const reminder = await safeTick(payload)
    const decision = await next()
    return reminder && decision.kind !== "reject" && !payload.signal.aborted ?
      {...decision,messages:[...decision.messages,reminder]} : decision
  }, {prepend:true})
  ctx.on("agent/turn-stopping",async payload => {
    const reminder = await safeTick(payload)
    if (reminder && !payload.signal.aborted) payload.agent.steer(reminder)
  })
}
