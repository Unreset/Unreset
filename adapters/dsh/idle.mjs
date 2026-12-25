// DSH desktop idle scheduling. Persist only session identity, end boundary and model route.
import {randomUUID} from 'node:crypto'
import {createRequire} from 'node:module'
import {join} from 'node:path'

export function watchIdle(ctx,seconds,role,snapshot,call,prompts,lease,sessionAllowed=null) {
 if (!(seconds>0) || !process.env.DSH_HOME) return
 ctx.inject(["sessionController","sessionPersistence","sessions"], web=>web.effect(()=>{
  const {DatabaseSync}=createRequire(import.meta.url)('node:sqlite')
  const db=new DatabaseSync(join(process.env.DSH_HOME,"memory-idle.sqlite"))
  db.exec("PRAGMA busy_timeout=3000; CREATE TABLE IF NOT EXISTS due(role TEXT,id TEXT,seq INTEGER,ts INTEGER,route TEXT,batch TEXT,PRIMARY KEY(role,id))")
  const forget=db.prepare('DELETE FROM due WHERE role=? AND id=? AND seq=?')
  const pending=db.prepare('SELECT * FROM due WHERE role=? AND ts<=? ORDER BY ts')
  const track=db.prepare('INSERT INTO due VALUES(?,?,?,?,?,NULL) ON CONFLICT(role,id) DO UPDATE SET seq=excluded.seq,ts=excluded.ts,route=excluded.route,batch=NULL WHERE excluded.seq>due.seq')
  const current=db.prepare('SELECT * FROM due WHERE role=? AND id=?')
  const mark=db.prepare('UPDATE due SET batch=? WHERE role=? AND id=? AND seq=? AND batch IS NULL')
  const route=agent=>{const c=agent?.session.requestHeader()?.config??agent?.model?.current?.()
    return c?.provider && c?.model ? JSON.stringify([c.provider,c.model]) : null}
  const clean=agent=>agent?.status==='idle'&&!agent.inbox.nextTurn.length&&!agent.inbox.nextStep.length
  let stopped=false, busy=false
  const abort=new AbortController()
  web.on("session/event",(s,e)=>{
   if (e.type!=="turn/end"||stopped||(sessionAllowed&&!sessionAllowed(s))) return
   const agent=web.agents.get(s.id)
   if(!agent || (s.header?.delegationDepth??0)>0)return
   // A new user turn supersedes the timer even if the turn later fails.
   for(let i=e.seq-1;i>=s.inheritedEventCount;i--){
    const x=s.eventAt(i)
    if (x?.type==="turn/start") break
    if (x?.type==="user/message" && x.data.source?.kind==="user"){
     const key=route(agent)
     if (key && e.data.reason?.kind==='completed') track.run(role,s.id,e.seq,e.time,key)
     else db.prepare("DELETE FROM due WHERE role=? AND id=? AND seq<?").run(role,s.id,e.seq)
     return
    }
   }
  })
  async function due(row) {
   const {id,seq,ts}=row
   const archived=()=>web.get("workspaceRegistry")?.archivedSessionIds.includes(id)
   const drop=()=>{if(!stopped)forget.run(role,id,seq)}
   if (archived())return drop()
   const same=()=>{
    if (stopped) return false
    const r=current.get(role,id)
    return r?.seq===seq && r.ts===ts && r.route===row.route && r.batch===row.batch
   }
   if (!same()) return
   const known = sessionAllowed ? await web.sessionController.resolveAgent(id) : null
   if (known && (stopped || known.error || !known.agent || !sessionAllowed(known.agent.session))) return
   if(row.batch) {
    const native={scope:"dsh:"+id,through:seq,turn:"idle-"+seq,call:"recheck:"+seq,idle:false}
    const prior=await call("rotation_status",{},native,abort.signal)
    if(prior.batch!==row.batch || prior.state==="sealed")return drop()
    const cycle=await call("rotation_observe",{},native,abort.signal)
    if(cycle.batch!==row.batch)return drop()
    if(cycle.state==="ready"){
     await call("rotation_seal",{boundary:cycle.boundary,checkpoint:null,after:null,detail:"idle_review_complete"},native,abort.signal)
     drop()
    }
    return
   }
   const stored=await web.sessionPersistence.stat(id)
   if (stopped) return
   if (!stored) return drop()
   if ((stored.header.delegationDepth??0)>0)return drop()
   const loaded=web.agents.get(id)
   if(loaded && !clean(loaded))return
   const found=known ?? await web.sessionController.resolveAgent(id)
   if (stopped||found.error||!clean(found.agent)) return
   const a=found.agent,s=a.session
   const advanced=()=>{for(let i=seq+1;i<s.seq;i++)if(["turn/start","turn/end","user/message","assistant/message"].includes(s.eventAt(i)?.type))return true;return false}
   const valid=()=>same()&&!archived()&&clean(a)&&s.id===id&&!advanced()&&s.eventAt(seq)?.type==='turn/end'&&s.eventAt(seq)?.time===ts&&route(a)===row.route
   if(!valid()){
    if(advanced()||route(a)!==row.route)drop()
    return
   }
   const scope="dsh:"+id
   const native={scope,through:seq,turn:"idle-"+seq,call:"idle:"+seq,idle:true,...snapshot(s,seq)}
   if(!native.messages.some(m=>m.role==="user"))return drop()
   await lease(scope,async()=>{
    if(!valid())return
    const prior=await call("rotation_status",{},native,abort.signal)
    if(prior.boundary&&prior.state!=="sealed"&&!(prior.kind==="idle"&&prior.through_seq===seq)){
     const last=await call("rotation_observe",{},{...native,idle:false},abort.signal)
     if(last.kind!=="idle"||last.state!=="ready")return
     await call("rotation_seal",{boundary:last.boundary,checkpoint:null,after:null,detail:"idle_review_complete"},native,abort.signal)
    }
    if(!valid())return
    const cycle=await call("rotation_observe",{},native,abort.signal)
    if (cycle.pending) return
    if (cycle.kind!=="idle" || cycle.through_seq!==seq || cycle.resolve_first || cycle.source_gaps || !cycle.batch) return drop()
    if (cycle.state==="ready") {
     await call("rotation_seal",{boundary:cycle.boundary,checkpoint:null,after:null,detail:"idle_review_complete"},native,abort.signal)
     return drop()
    }
    if (cycle.state!=="review")return
    if(!valid())return
    const text=prompts.idle.replace("{batch}",()=>cycle.batch)
    // Claim before delivery. A restart never resends an uncertain delivery.
    if (mark.run(cycle.batch,role,id,seq).changes!==1) return
    a.followup({id:randomUUID(),role:"user",source:{kind:"memory-core-idle",form:"snapshot",sections:[{name:"memory-core-idle",text}]},content:[{type:"text",text}]})
    if(!await web.sessions.flush(s))throw Error("DSH did not acknowledge the idle turn")
   })
  }
  async function run(){
   if(busy||stopped)return
   busy=true
   try{for(const r of pending.all(role,Date.now()-seconds*1000)){
    if(stopped)break
    try{await due(r)}catch(e){if(!stopped)console.error('[memory-core-dsh] idle',e.message)}
   }}finally{busy=false}
  }
  const timer=setInterval(run,Math.min(seconds*1000,60_000))
  timer.unref()
  void run()
  return ()=>{stopped=true;clearInterval(timer);abort.abort();db.close()}
 }))
}

