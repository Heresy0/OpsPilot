<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { eventHref, explain } from './events'
type Service = {service: string; environment: string; version: string; owner: string; enabled: boolean; revision: number;
  sources: string[]; editable: boolean; version_locked: boolean}
type Rule = {allow_events?: boolean; service: string; environment: string; rule: string; paused: boolean; daily_calls: number; expires_at: string; model_budget: number; tool_budget: number}
const names = { waiting: '排队中', leased: '准入检查', running: '执行中', completed: '已完成', partial: '有限结果',
  failed: '失败', cancelled: '已取消', skipped: '已跳过', review: '需人工核查' }
const reasons: Record<string, string> = {
  SERVICE_AUTO_QUEUE_FULL: '本服务的自动诊断等待队列已满', NOT_AUTHORIZED: '未获得自动诊断授权',
  AUTHORIZATION_CHANGED: '授权已变更，请重新核对', SERVICE_DISABLED_OR_CHANGED: '登记已停用或变更',
  REVISION_CHANGED: '工单已修订，请核查', ALERT_MISMATCH: '告警与授权不一致', NETWORK_ERROR: '观测源连接失败',
  AUTHORIZATION_EXPIRED: '自动诊断授权已过期', ALERT_RECOVERED: '告警已恢复', DAILY_BUDGET: '当日预算不足',
  QUEUE_FULL: '全局等待队列已满', AUTOMATION_PAUSED: '已暂停自动诊断', COOLDOWN: '仍在冷却期',
}
type Job = {id: string; event_id?: string; incident_id: string; rule: string | null; service: string; environment: string; state: keyof typeof names;
  attempts: number; reason: string | null; cancel_requested: boolean; created_at: string; reserved: number}
const props = defineProps<{fetcher: (url:string, options?:RequestInit)=>Promise<Response>;canOpen:boolean}>()
const emit = defineEmits<{changed: []; 'open-incident':[id:string]}>()
const records = ref<Service[]>([]), rules = ref<Rule[]>([]), jobs = ref<Job[]>([])
const busy = ref(false), enabled = ref(false), message = ref(''), error = ref('')
const draft = ref<{service:string; environment:string; version:string; revision:number|null; enabled:boolean; version_locked:boolean}>()
const controller = new AbortController()
onUnmounted(()=>controller.abort())
const scope = (r:{service:string;environment:string}) => new URLSearchParams({service:r.service, environment:r.environment})
async function request(path:string, method='GET', data?:unknown) {
  const res = await props.fetcher('/api/v1/'+path, {method, signal:controller.signal,
    headers: {'Content-Type':'application/json'}, body: JSON.stringify(data)})
  const body = await res.json()
  if (!res.ok) throw new Error(typeof body.detail === 'string' ? body.detail : '请检查服务名称与版本格式。')
  return body
}
async function load() {
  const [directory, queue] = await Promise.all([request('services'),request('diagnosis-queue')])
  records.value = directory.items; enabled.value = queue.enabled; jobs.value = queue.items
  rules.value = enabled.value ? (await request('services/automation')).items : []
}
async function perform(work:()=>Promise<void>) {
  if (busy.value) return
  busy.value=true; error.value=''; message.value=''
  try { await work() } catch (e) { error.value = e instanceof Error ? e.message : '操作失败，请刷新核对。' }
  finally {busy.value=false}
}
onMounted(()=>perform(load))
const save = () => perform(async()=>{
  if(!draft.value) return
  const {service, environment, version, revision, enabled} = draft.value
  await request('services','PUT',{service,environment,version,revision,enabled})
  draft.value=undefined;emit('changed');await load();message.value='已更新服务登记。'
})
const probe = (r:Service) => perform(async()=>{
  const results = await request('services/probe?'+scope(r),'POST')
  message.value=r.service+' · '+(Object.entries(results).map(([key,ok])=>key+' '+(ok?'可达':'不可达')).join(' / ')||'暂无可探测来源')
})
const pause = (r:Rule)=>perform(async()=>{
  await request('services/automation?'+scope(r)+'&paused='+!r.paused,'POST');await load()
})
const cancel = (j:Job)=>perform(async()=>{
  await request('diagnosis-queue/'+j.id+'/cancel','POST');await load()
})
</script>
<template>
  <section class="operations" :aria-busy="busy">
    <header><h2>服务目录</h2>
      <button class="secondary" :disabled="busy" @click="perform(load)">刷新</button>
      <button class="primary" :disabled="busy" @click="draft={service:'',environment:'staging',version:'',revision:null,enabled:true,version_locked:false}">登记服务</button>
    </header>
    <p v-if="error" role="alert">{{ error }}</p><p v-if="message" role="status">{{ message }}</p>
    <form v-if="draft" @submit.prevent="save">
      <label>服务名<input v-model.trim="draft.service" :disabled="draft.revision!==null" required maxlength="80" pattern="[a-zA-Z0-9_\-]+"></label>
      <label>环境<select v-model="draft.environment" :disabled="draft.revision!==null"><option>staging</option><option>production</option></select></label>
      <label>版本<input v-model.trim="draft.version" :disabled="draft.version_locked" required maxlength="40"></label>
      <label><input type="checkbox" v-model="draft.enabled"> 启用</label>
      <button class="primary" :disabled="busy">保存</button><button type="button" class="secondary" @click="draft=undefined">取消</button>
      <small>登记后可创建工单。观测端点、路由和修复权限由服务端配置，停用后不再接收新工单派发。</small>
    </form>
    <article v-for="r in records" :key="scope(r).toString()">
      <div><strong>{{r.service}}</strong> · {{r.environment}} · {{r.version}} · {{r.enabled?'已启用':'已停用'}}
        <small>负责人 {{r.owner}}　修订 {{r.revision}}　{{r.sources.join(' / ')||'尚未接入观测源'}}</small></div>
      <button class="secondary" :disabled="busy || !r.enabled" @click="probe(r)">检查连接</button>
      <button v-if="r.editable" class="secondary" :disabled="busy" @click="draft={...r}">编辑</button>
    </article>
    <p v-if="!records.length && !busy">尚未登记服务。</p>
    <header><h2>自动诊断授权</h2></header>
    <p v-if="!rules.length">暂无授权规则，默认由值班人员发起诊断。</p>
    <article v-for="r in rules" :key="scope(r).toString()+r.rule">
      <div>{{r.service}} · {{r.environment}} · {{r.rule}} · {{r.paused?'已暂停':Date.parse(r.expires_at)<=Date.now()?'已过期':'已授权'}}
        <small>{{ r.allow_events ? '允许同规则事件诊断，启动前逐项核对' : '仅授权单告警' }} · 每日模型上限 {{r.daily_calls}} 次 · 每次模型 {{r.model_budget}} / 工具 {{r.tool_budget}} · 到期 {{new Date(r.expires_at).toLocaleString()}}</small></div>
      <button class="secondary" :disabled="busy" @click="pause(r)">{{r.paused?'恢复':'暂停'}}本服务自动诊断</button>
    </article>
    <header><h2>诊断队列</h2><span>当前身份 · 最近 100 条，活跃任务优先</span></header>
    <p v-if="!jobs.length">{{enabled?'暂无任务':'队列未启用'}}</p>
    <article v-for="j in jobs" :key="j.id">
      <div><strong>{{j.service}}</strong> · {{j.environment}} · {{j.rule || '手动提交'}} · {{names[j.state]}}
        <small>{{new Date(j.created_at).toLocaleString()}} · 认领 {{j.attempts}} 次 · 自动预算 {{j.reserved}} 次
          <span v-if="j.reason" :title="j.reason"> · {{ reasons[j.reason] || explain(j.reason) }}</span>
          <span v-if="j.state === 'waiting' && j.attempts"> · 等待重试</span>
          <span v-if="j.state === 'skipped'"> · 可打开工单人工核查</span></small>
        <a v-if="j.event_id" :href="eventHref(j, j.event_id)" :title="j.event_id">故障事件 {{ j.event_id.slice(0, 8) }} ↗</a>
      </div>
      <button class="secondary" :disabled="!canOpen" @click="emit('open-incident',j.incident_id)">打开工单</button>
      <button v-if="['waiting','leased','running'].includes(j.state)" :disabled="busy||j.cancel_requested" class="secondary" @click="cancel(j)">{{j.cancel_requested?'正在取消':'取消任务'}}</button>
    </article>
  </section>
</template>
<style scoped>
article a { color: var(--lavender-ink); text-underline-offset: 3px; }
.operations {font-size:14px; color:var(--muted); background:var(--surface); border:1px solid var(--line); border-radius:var(--radius);overflow:hidden}
header, article, form {display:flex;align-items:center;flex-wrap:wrap;gap:10px;padding:16px 20px;border-bottom:1px solid var(--divider)}
header, form {background:var(--surface-soft)}
h2, strong {color:var(--ink);font-size:16px;margin:0}
h2, article div {margin-right:auto;overflow-wrap:anywhere}
small {display:block; margin-top:6px;flex-basis:100%}
label {display:grid;gap:5px;max-width:100%}
p {padding:0 20px}
[role=alert] {color:var(--danger)}
</style>
