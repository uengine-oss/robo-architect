<script setup>
/**
 * 고객 화면 조각 자리 — 실행 중 불러온 확장의 `elements` 가운데 이 `name` 의 것을 웹 컴포넌트로 끼운다.
 *
 * 확장 모듈이 `customElements.define(tag, …)` 를 하고, 여기서는 그 태그를 만들어 붙인다(프레임워크 무관).
 * 조각에는 `robo` 속성으로 `{ customer, slot }` 을 넘긴다. 조각이 없거나 못 읽으면 **아무것도 그리지 않는다**.
 */
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { customer, customerSource } from './customer.js'

const props = defineProps({ name: { type: String, required: true } })
const host = ref(null)
const nodes = []

onMounted(async () => {
  for (const el of customerSource.elements || []) {
    if (el.slot !== props.name) continue
    try {
      if (!customElements.get(el.tag)) await import(/* @vite-ignore */ el.url)
      if (!customElements.get(el.tag)) throw new Error(`${el.url} 가 ${el.tag} 를 정의하지 않았다`)
      const node = document.createElement(el.tag)
      node.robo = { customer: customer.id, slot: props.name }
      host.value?.appendChild(node)
      nodes.push(node)
    } catch (e) {
      console.warn(`[robo] 고객 화면 조각을 읽지 못해 비워 둡니다(${props.name} · ${el.tag})`, e)
    }
  }
})

onBeforeUnmount(() => { for (const n of nodes) n.remove() })
</script>

<template>
  <div ref="host" class="ext-slot" :data-slot="name"></div>
</template>

<style scoped>
.ext-slot:empty { display: none; }
</style>
