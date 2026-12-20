<script setup lang="ts">
defineProps<{ history: string[]; next: number | string | null; busy: boolean }>()
defineEmits<{ turn: [history: string[]] }>()
</script>
<template>
  <div class="pager">
    <span><slot /></span>
    <button type="button" class="secondary" :disabled="busy || !history.length"
      @click="$emit('turn', history.slice(0, -1))">上一页</button>
    第 {{ history.length + 1 }} 页
    <button type="button" class="secondary" :disabled="busy || next == null"
      @click="$emit('turn', [...history, String(next)])">下一页</button>
  </div>
</template>
<style scoped>
.pager { display: flex; align-items: center; flex-wrap: wrap; gap: 9px; padding: 10px 22px; background: var(--surface-soft); }
span { margin-right: auto; }
@media (max-width: 530px) { .pager { padding-inline: 14px; } span:not(:empty) { flex-basis: 100%; } }
</style>
