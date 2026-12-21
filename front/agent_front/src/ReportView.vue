<script setup lang="ts">
import { computed, h, type VNode } from 'vue'
import { at, eventHref, levels, type EventDetail, type Snapshot } from './events'
const headingTags = ['h2', 'h3', 'h4'] as const
const conclusionHeadings = new Set(['当前结论', '诊断结论', '当前判断', '结论'])
const legacySectionHeadings = new Set([
  '工具执行记录', '待验证假设', '核查范围与限制', '诊断、调查与停止原因',
  '观测', '已复核观测', '已保留的来源观测', '原因假设', '处理建议',
  '待确认建议', '未发布的建议', '协作过程', '共享证据需求', '信息缺口',
])
type ReportTextBlock = { tag: 'p' | 'pre' | typeof headingTags[number]; text: string }
type ReportListBlock = { tag: 'ul' | 'ol'; items: ReportListItem[] }
type ReportListItem = { text: string; number?: number; children: ReportListBlock[] }
type ReportBlock = ReportTextBlock | ReportListBlock
type ReportSection = { kind: 'body' | 'conclusion' | 'detail' | 'footer'; blocks: ReportBlock[] }
const props = defineProps<{ snapshot?: Snapshot; currentEvent?: EventDetail; text: string; tinted?: boolean; evidenceIds?: readonly string[] }>()
const knownEvidence = computed(() => new Set(props.evidenceIds))
const indentation = (prefix: string) => prefix.replaceAll('\t', '    ').length
// Stored legacy reports mark section headings with a trailing colon.
const legacySectionName = (line: string) => {
  const label = line.match(/^(\S.*?)[：:]\s*$/)?.[1]
  const name = label?.replace(/\s*(?:（[^（）]*）|\([^()]*\))\s*$/, '').trim()
  return name && (legacySectionHeadings.has(name) || conclusionHeadings.has(name)) ? name : undefined
}
// Vue text interpolation escapes source text. Reports never enter v-html.
const blocks = computed(() => {
  const result: ReportBlock[] = [], levels: { indent: number; list: ReportListBlock }[] = []
  let inCode = false, code = ''
  for (const line of props.text.split(/\r?\n/)) {
    if (line.trim().startsWith('```')) {
      levels.length = 0
      if (inCode) { result.push({ tag: 'pre', text: code }); code = '' }
      inCode = !inCode; continue
    }
    if (inCode) { code += line + '\n'; continue }
    if (!line.trim()) continue

    const marker = line.match(/^([ \t]*)(?:[-*+][ \t]+|(\d{1,9})(?:[.)][ \t]+|、[ \t]*))(.+)$/)
    if (marker) {
      const indent = indentation(marker[1]!)
      const tag = marker[2] ? 'ol' : 'ul'
      while ((levels.at(-1)?.indent ?? -1) > indent) levels.pop()
      let level = levels.at(-1)
      if (level?.indent === indent && level.list.tag !== tag) {
        levels.pop()
        level = levels.at(-1)
      }
      if (level?.indent !== indent) {
        const list: ReportListBlock = { tag, items: [] }
        const parent = level?.list.items.at(-1)
        if (parent) parent.children.push(list)
        else result.push(list)
        level = { indent, list }
        levels.push(level)
      }
      level.list.items.push({ text: marker[3]!, number: marker[2] ? Number(marker[2]) : undefined, children: [] })
      continue
    }

    const prefix = line.match(/^([ \t]+)\S/)?.[1]
    const level = levels.at(-1)
    if (prefix && level && indentation(prefix) > level.indent) {
      level.list.items.at(-1)!.text += `\n${line.trimStart()}`
      continue
    }
    levels.length = 0
    const heading = line.match(/^(#{1,3})\s+(.+)$/)
    if (heading) {
      result.push({ tag: headingTags[heading[1]!.length - 1]!, text: heading[2]! })
      continue
    }
    result.push({ tag: legacySectionName(line) ? 'h3' : 'p', text: line })
  }
  if (inCode) result.push({ tag: 'pre', text: code })
  return result
})
const sections = computed<ReportSection[]>(() => {
  const introduction: ReportSection = { kind: 'body', blocks: [] }
  let section = introduction
  const result = [introduction]
  for (const block of blocks.value) {
    if (block.tag === 'h3') {
      const name = legacySectionName(block.text) ?? block.text.trim()
      section = { kind: conclusionHeadings.has(name) ? 'conclusion' : 'detail', blocks: [] }
      result.push(section)
    }
    section.blocks.push(block)
  }
  const populated = result.filter(section => section.blocks.length > 0)
  const conclusion = populated.find(section => section.kind === 'conclusion')
  if (!props.tinted || !conclusion) return populated

  const ordered = [conclusion, ...populated.filter(section => section !== conclusion && section !== introduction)]
  if (introduction.blocks.length) {
    ordered.push({
      kind: 'footer',
      blocks: introduction.blocks.map(block => block.tag === 'h2' ? { ...block, tag: 'p' } : block),
    })
  }
  return ordered
})
const fragments = (text: string) => text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map(value => ({
  tag: value.startsWith('**') ? 'strong' : value.startsWith('`') ? 'code' : 'span',
  text: value.startsWith('**') ? value.slice(2, -2) : value.startsWith('`') ? value.slice(1, -1) : value,
}))
const referenceIds = (block: ReportListBlock) => {
  if (block.tag !== 'ul' || !knownEvidence.value.size) return null

  const ids = new Set<string>()
  for (const item of block.items) {
    const id = item.text.match(/^([^\r\n]+?) \/ [^\r\n]+$/)?.[1]?.trim()
    if (!id || !knownEvidence.value.has(id) || item.children.length) return null
    ids.add(id)
  }
  return [...ids]
}
const renderNestedList = (block: ReportListBlock): VNode => {
  const ids = referenceIds(block)
  if (!ids) return ReportList({ block })

  return h('div', { class: 'report-references' }, [
    h('span', { 'aria-hidden': 'true' }, '证据'),
    h('ul', { role: 'list', 'aria-label': '证据引用' }, ids.map(id => h('li', id))),
  ])
}
const ReportList = ({ block }: { block: ReportListBlock }): VNode =>
  h(block.tag, { class: 'report-list' }, block.items.map(item => h('li', { value: item.number }, [
    ...fragments(item.text).map(fragment => h(fragment.tag, fragment.text)),
    ...item.children.map(renderNestedList),
  ])))
</script>

<template>
  <article class="diagnosis-report" :class="{ 'tinted-report': tinted }" aria-label="诊断报告">
    <aside v-if="snapshot" class="joint" aria-label="报告快照">
      <strong>联合诊断 · 修订 {{ snapshot.revision }}</strong>
      <span>观测于 {{ at(snapshot.observed_at) }} · 活动 {{ snapshot.active_count }}/{{ snapshot.total_count }}
        · 最高 {{ levels[snapshot.peak_severity] }}<template v-if="snapshot.omitted_count"> · 省略 {{ snapshot.omitted_count }} 条明细</template></span>
      <template v-if="currentEvent?.event_id === snapshot.event_id">
        <strong v-if="currentEvent.revision > snapshot.revision" class="changed" role="status">事件有更新，当前修订 {{ currentEvent.revision }}。本轮报告保留原始快照。</strong>
        <a :href="eventHref(snapshot, snapshot.event_id)">核对全部成员和时间线 ↗</a>
      </template>
      <span v-else>尚未核对最新修订，请查看事件关联状态。</span>
    </aside>
    <div class="report-reading-column">
      <div v-for="(section, sectionIndex) in sections" :key="sectionIndex" class="report-section" :class="`report-section-${section.kind}`">
        <template v-for="(block, index) in section.blocks" :key="index">
          <ReportList v-if="'items' in block" :block="block" />
          <component v-else :is="block.tag">
            <template v-if="block.tag === 'pre'">{{ block.text }}</template>
            <template v-else><component v-for="(fragment, i) in fragments(block.text)" :key="i" :is="fragment.tag">{{ fragment.text }}</component></template>
          </component>
        </template>
      </div>
    </div>
  </article>
</template>

<style scoped>
.joint { display: grid; gap: 5px; margin-bottom: 18px; padding: 14px; border-left: 3px solid var(--lavender-ink);
  background: var(--surface-lavender); font-size: 13px; overflow-wrap: anywhere; }
.joint a { color: var(--lavender-ink); text-underline-offset: 3px; }
.joint .changed { color: var(--danger); }
.diagnosis-report {
  padding: 21px 24px;
  border-radius: 10px;
  background: var(--surface-soft);
  color: var(--ink);
  font-size: 14px;
  line-height: 1.95;
  overflow-wrap: anywhere;
}
.report-reading-column { max-inline-size: 680px; }
h2, h3, h4 { margin: 20px 0 8px; font-weight: 600; line-height: 1.45; }
h2 { color: var(--ink); font-size: 19px; }
.report-section > h2:first-child { margin-bottom: 13px; padding-bottom: 12px; border-bottom: 1px solid var(--line); }
h3 { font-size: 16px; }
h4 { font-size: 14px; }
p { margin: 8px 0; white-space: pre-wrap; }
.report-section > :first-child { margin-top: 0; }
.report-section > :last-child { margin-bottom: 0; }
.report-section :deep(.report-list) { margin: 8px 0; padding-inline-start: 1.35em; }
.report-section > .report-list:last-child { margin-bottom: 0; }
.report-section :deep(li) { padding-inline-start: 3px; white-space: pre-wrap; }
.report-section :deep(li + li) { margin-top: 7px; }
.report-section :deep(li::marker) { color: var(--lavender-ink); }
.report-section :deep(li > .report-list) { margin: 4px 0 0; color: var(--muted); font-size: 13px; }
.report-section :deep(li > .report-list > li + li) { margin-top: 2px; }
.report-section :deep(.report-references), .report-section :deep(.report-references ul) {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 2px 8px;
}
.report-section :deep(.report-references) { margin-top: 3px; color: var(--muted); font-size: 12px; line-height: 1.6; }
.report-section :deep(.report-references ul) { min-width: 0; margin: 0; padding: 0; list-style: none; }
.report-section :deep(.report-references li) { margin: 0; padding: 0; font-family: ui-monospace, Consolas, monospace; }
.report-section :deep(code) { padding: 2px 5px; border-radius: 4px; background: var(--surface); color: var(--ink); }
pre {
  max-height: 360px;
  overflow: auto;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--surface);
  white-space: pre-wrap;
}

@media (max-width: 680px) {
  .diagnosis-report { padding: 16px; }
}

.tinted-report { padding: clamp(14px, 2vw, 20px); background: #f8f7fd; line-height: 1.8; }
.report-section + .report-section { margin-top: 18px; }
.tinted-report .report-section > h2:first-child {
  margin-bottom: 6px;
  padding-bottom: 0;
  border: 0;
  color: var(--heading);
  font-size: 17px;
  font-weight: 550;
}
.tinted-report h3 { color: #5b4c73; font-size: 15px; font-weight: 550; }
.tinted-report .report-section-detail > h3 { position: relative; padding-inline-start: 10px; }
.tinted-report .report-section-detail > h3::before {
  content: '';
  position: absolute;
  inset-block-start: .32em;
  inset-inline-start: 0;
  inline-size: 2px;
  block-size: 12px;
  border-radius: 2px;
  background: #b4a5df;
}
.tinted-report .report-section-conclusion > h3 {
  inline-size: fit-content;
  max-inline-size: 100%;
  padding: 3px 8px;
  border-radius: 6px;
  background: var(--surface-lavender);
  font-size: 16px;
  font-weight: 600;
}
.report-section-detail + .report-section-detail { padding-top: 14px; border-top: 1px solid var(--divider); }
.tinted-report .report-section + .report-section-footer { margin-top: 12px; }
.report-section-footer { display: flex; flex-wrap: wrap; gap: 2px 10px; color: var(--muted); font-size: 12px; }
.report-section-footer > p { margin: 0; }
</style>
