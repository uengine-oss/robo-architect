<script setup>
/**
 * 표준항목(데이터 사전) 검색 · 확정 팝업 — 속성 표의 표준 배지를 누르면 열린다(2026-11-30).
 *
 * 서버 `/api/standard-items/*` 가 공급원(고객 확장이 꽂은 MCP 등)을 그대로 묻고, 확정할 때 다시 물어 확인한다.
 * 공급원이 꺼진 망에서는 배지도 이 팝업도 나오지 않는다(STANDARD_ITEMS_VISIBLE).
 * 표준을 고르면 같이 바꿀 속성(FK · CQRS · 같은 Aggregate 의 Command · Event 같은 이름)을 미리 보여 주고,
 * 체크한 것만 한 트랜잭션으로 같이 확정한다(전파). 되돌리기는 그 묶음을 통째로. 영문 name 은 표준 ID 로 바뀐다
 * (FK 힌트 · GWT 예시 키도 서버가 같이 고친다).
 */
import { computed, ref, watch } from 'vue'

const props = defineProps({
  visible: { type: Boolean, default: false },
  property: { type: Object, default: null } // { id, name, displayName, std: {...} }
})
const emit = defineEmits(['close', 'applied'])

const query = ref('')
const loading = ref(false)
const error = ref('')
const items = ref([])
const source = ref('')
const picked = ref(null)
const applyDisplayName = ref(true)
const saving = ref(false)
const widened = ref([]) // 원래 말로 0건이라 서버가 넓혀 물은 말들
const lastQuery = ref('')
// 지금 목록이 무엇으로 찾은 것인가 — 'generated'(생성할 때 원래 이름으로 조회한 후보) · 'search'(이 창에서 검색)
const listFrom = ref('')
const targets = ref([]) // 같이 바꿀 속성 미리 보기 — [{id, displayName, parentName, reason, selected, ...}]
const targetsLoading = ref(false)
const selectedTargets = computed(() => targets.value.filter((t) => t.selected))
const PARENT_KO = { Aggregate: 'Aggregate', Command: 'Command', Event: 'Event', ReadModel: 'ReadModel' }

const std = computed(() => props.property?.std || {})
// 원래 이름 — 자동 확정이면 표시 이름이 이미 표준 이름이라, 생성 때 조회에 쓴 이름은 originalDisplayName 에 있다
const originalName = computed(() => std.value.originalDisplayName || props.property?.displayName || props.property?.name || '')
const STATE_KO = {
  matched: '정확 일치(확정 전)', suggested: '추천(확정 전)', candidates: '확정 안 됨 — 아래 후보에서 골라 주세요',
  not_found: '표준 없음 — 다른 말로 검색해 보세요', unverified: '표준 미확인(조회 실패)'
}
const isConfirmed = computed(() => std.value.standardMatch === 'confirmed')
const confirmedBy = computed(() => ({ auto: '자동', reference: '참조' }[std.value.standardConfirmedBy] || '직접'))
// 생성 때 원래 이름으로 못 찾아 넓혀 물은 말(서버 메모에 남아 있다)
const generatedWidened = computed(() => {
  const m = /로는 없어 (.+?) 로 넓혀 찾음/.exec(std.value.standardNote || '')
  return m ? m[1] : ''
})
// '로' / '으로' — 끝 글자에 받침이 있으면(ㄹ 받침 제외) '으로'
function ro(word) {
  const c = String(word || '').trim().replace(/[‘’'\s]+$/, '').slice(-1).charCodeAt(0) - 0xac00
  if (!(c >= 0 && c <= 11171)) return '로'
  const jong = c % 28
  return jong === 0 || jong === 8 ? '로' : '으로'
}
const listLabel = computed(() => {
  const n = items.value.length
  if (!n) return ''   // 0건이면 아래 '찾은 표준이 없습니다' 하나만
  if (listFrom.value === 'search') return `‘${lastQuery.value}’${ro(lastQuery.value)} 검색한 결과 ${n}건`
  if (listFrom.value === 'generated') {
    const g = generatedWidened.value
    const wide = g ? ` — 그 말로는 없어 ${g}${ro(g)} 넓혀 찾음` : ''
    return `설계를 만들 때 ‘${originalName.value}’${ro(originalName.value)} 조회한 후보 ${n}건${wide}`
  }
  return ''
})
function isCurrent(it) {
  return isConfirmed.value && it.id && it.id === std.value.standardId
}
const candidates = computed(() => {
  try {
    return JSON.parse(std.value.standardCandidatesJson || '[]') || []
  } catch {
    return []
  }
})

async function search() {
  const q = query.value.trim()
  if (!q) return
  loading.value = true
  error.value = ''
  picked.value = null
  try {
    const r = await fetch(`/api/standard-items/search?q=${encodeURIComponent(q)}`)
    const body = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(body.detail || `검색 실패(${r.status})`)
    items.value = body.items || []
    listFrom.value = 'search'
    source.value = body.source || ''
    widened.value = body.widened || []
    lastQuery.value = q
    if (body.error) error.value = `표준 미확인: ${body.error}`
    else if (!items.value.length) error.value = `‘${q}’${ro(q)} 찾은 표준이 없습니다.`
  } catch (e) {
    items.value = []
    error.value = String(e?.message || e)
  } finally {
    loading.value = false
  }
}

watch(
  () => [props.visible, props.property?.id],
  ([v]) => {
    if (!v) return
    query.value = originalName.value   // 검색어 기본값은 원래 이름(확정된 표준 이름이 아니라)
    items.value = candidates.value
    listFrom.value = items.value.length ? 'generated' : ''
    picked.value = null
    error.value = ''
    widened.value = []
    targets.value = []
    applyDisplayName.value = true
    if (!items.value.length && query.value) search()
  },
  { immediate: true }
)

const embedded = computed(() => props.property?.embedded || null)

function pick(it) {
  if (!it.active) return
  picked.value = it
  if (!embedded.value) loadTargets(it)   // enum · VO 필드는 같이 바꿀 곳 목록이 없다(enum 은 타입 쓰는 속성을 서버가 같이 바꾼다)
}

function embeddedBody(extra = {}) {
  const e = embedded.value || {}
  return { aggregateId: props.property?.aggregateId, kind: e.kind, enumName: e.enumName, voName: e.voName, fieldName: e.fieldName, ...extra }
}

async function loadTargets(it) {
  if (!props.property?.id) return
  targetsLoading.value = true
  targets.value = []
  try {
    const r = await fetch('/api/standard-items/propagation', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ propertyId: props.property.id, standardId: it.id })
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(body.detail || `같이 바꿀 곳을 못 읽었습니다(${r.status})`)
    if (picked.value === it) targets.value = body.targets || []
  } catch (e) {
    error.value = String(e?.message || e)
  } finally {
    targetsLoading.value = false
  }
}

function targetNow(t) {
  if (t.standardMatch === 'confirmed') return `✔ ${t.standardId || ''}${t.standardConfirmedBy === 'auto' ? ' 자동' : ''}`
  return t.standardId ? `${t.standardMatch} ${t.standardId}` : t.standardMatch || '—'
}

async function apply() {
  if (!picked.value || !props.property?.id) return
  saving.value = true
  error.value = ''
  if (embedded.value) {
    try {
      const r = await fetch('/api/standard-items/embedded/apply', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(embeddedBody({ standardId: picked.value.id, standardName: picked.value.name, applyDisplayName: applyDisplayName.value }))
      })
      const body = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error(body.detail || `확정 실패(${r.status})`)
      emit('applied', { ...body, embedded: true })
      emit('close')
    } catch (e) {
      error.value = String(e?.message || e)
    } finally {
      saving.value = false
    }
    return
  }
  try {
    const r = await fetch('/api/standard-items/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        propertyId: props.property.id,
        standardId: picked.value.id,
        standardName: picked.value.name,
        applyDisplayName: applyDisplayName.value,
        propagateTo: selectedTargets.value.map((t) => t.id)
      })
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(body.detail || `확정 실패(${r.status})`)
    emit('applied', body)
    emit('close')
  } catch (e) {
    error.value = String(e?.message || e)
  } finally {
    saving.value = false
  }
}

async function revert() {
  if (!props.property?.id) return
  saving.value = true
  error.value = ''
  if (embedded.value) {
    try {
      const r = await fetch('/api/standard-items/embedded/revert', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(embeddedBody())
      })
      const body = await r.json().catch(() => ({}))
      if (!r.ok) throw new Error(body.detail || `되돌리기 실패(${r.status})`)
      emit('applied', { ...body, embedded: true })
      emit('close')
    } catch (e) {
      error.value = String(e?.message || e)
    } finally {
      saving.value = false
    }
    return
  }
  try {
    const r = await fetch('/api/standard-items/revert', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ propertyId: props.property.id })
    })
    const body = await r.json().catch(() => ({}))
    if (!r.ok) throw new Error(body.detail || `되돌리기 실패(${r.status})`)
    emit('applied', body)
    emit('close')
  } catch (e) {
    error.value = String(e?.message || e)
  } finally {
    saving.value = false
  }
}

function fmtLen(it) {
  if (it.dataLength == null) return ''
  return it.decimalLength ? `${it.dataLength},${it.decimalLength}` : String(it.dataLength)
}
</script>

<template>
  <Teleport to="body">
    <div v-if="visible" class="std-modal__backdrop" @click.self="emit('close')">
      <div class="std-modal" role="dialog" aria-label="표준항목 검색">
        <div class="std-modal__header">
          <div class="std-modal__title">
            표준항목 — {{ property?.displayName || property?.name }}
            <span class="std-modal__mono">({{ property?.name }})</span>
          </div>
          <button class="std-modal__close" @click="emit('close')">×</button>
        </div>

        <div class="std-modal__body">
          <div class="std-modal__orig">원래 이름 <b>{{ originalName }}</b></div>
          <div v-if="isConfirmed" class="std-modal__now std-modal__now--confirmed">
            <span class="std-modal__tag">확정 · {{ confirmedBy }}</span>
            <b>{{ std.standardName }}</b> <span class="std-modal__mono">({{ std.standardId }})</span>
            <span v-if="std.standardScore != null" class="std-modal__note"> · 점수 {{ Number(std.standardScore).toFixed(2) }}</span>
          </div>
          <div v-else-if="std.standardMatch" class="std-modal__now">
            지금: <b>{{ STATE_KO[std.standardMatch] || std.standardMatch }}</b>
            <span v-if="std.standardId && std.standardMatch !== 'candidates'"> · {{ std.standardName }} ({{ std.standardId }})</span>
          </div>

          <form class="std-modal__search" @submit.prevent="search">
            <input v-model="query" class="std-modal__input" placeholder="표준항목명 또는 ID" />
            <button class="btn" type="submit" :disabled="loading">{{ loading ? '찾는 중…' : '검색' }}</button>
          </form>

          <div v-if="listLabel" class="std-modal__listlabel">{{ listLabel }}</div>
          <div v-if="widened.length && items.length" class="std-modal__widened">
            ‘{{ lastQuery }}’ 로는 없어 {{ widened.map((w) => `‘${w}’`).join(' · ') }} 로 넓혀 찾았습니다.
          </div>
          <div v-if="error" class="std-modal__error">{{ error }}</div>

          <table v-if="items.length" class="std-modal__table">
            <thead>
              <tr>
                <th>표준항목명</th><th>ID</th><th>값유형</th><th>자리수</th><th>코드</th><th>상태</th><th>주관부서</th><th>점수</th>
              </tr>
            </thead>
            <tbody>
              <tr
                v-for="it in items"
                :key="`${it.id}-${it.name}`"
                :class="{ picked: picked && picked.id === it.id && picked.name === it.name, inactive: !it.active, current: isCurrent(it) }"
                :title="it.active ? (it.definition || '') : '사용 중이 아닌 표준 — 고를 수 없습니다'"
                @click="pick(it)"
              >
                <td>{{ it.name }}<span v-if="isCurrent(it)" class="std-modal__tag std-modal__tag--sm">지금 확정</span></td>
                <td class="std-modal__mono">{{ it.id }}</td>
                <td>{{ it.valueType }}</td>
                <td>{{ fmtLen(it) }}</td>
                <td>{{ it.codeItem }}</td>
                <td>{{ it.status }}</td>
                <td>{{ it.dept }}</td>
                <td>{{ it.score == null ? '' : Number(it.score).toFixed(2) }}</td>
              </tr>
            </tbody>
          </table>
          <div v-if="embedded && picked" class="std-modal__muted">
            {{ embedded.kind === 'enum' ? 'enum 이름이 바뀌면 이 enum 을 타입으로 쓰는 속성(이 Aggregate · 그 Command · 그 Event)의 타입도 같이 바뀝니다.' : embedded.kind === 'vo' ? 'VO 이름이 바뀌면 이 VO 를 타입으로 쓰는 속성(이 Aggregate · 그 Command · 그 Event, 목록 포함)의 타입도 같이 바뀝니다. 안의 필드는 데이터 탭에서.' : 'VO 의 이 필드만 바뀝니다.' }}
          </div>
          <div v-if="picked && !embedded" class="std-modal__targets">
            <div class="std-modal__targets-head">
              같이 바꿀 곳
              <span v-if="targetsLoading"> — 찾는 중…</span>
              <span v-else> — {{ targets.length }}곳 중 {{ selectedTargets.length }}곳 선택</span>
            </div>
            <div v-if="!targetsLoading && !targets.length" class="std-modal__muted">
              이 속성을 참조하거나 같은 값을 담는 다른 속성이 없습니다.
            </div>
            <label v-for="t in targets" :key="t.id" class="std-modal__target">
              <input v-model="t.selected" type="checkbox" />
              <span class="std-modal__tparent">{{ PARENT_KO[t.parentType] || t.parentType }} · {{ t.parentName }}</span>
              <span class="std-modal__tname">{{ t.displayName }} <span class="std-modal__mono">({{ t.name }})</span></span>
              <span class="std-modal__muted">{{ t.reason }} · 지금 {{ targetNow(t) }}</span>
            </label>
          </div>
          <div v-if="source" class="std-modal__source">출처 {{ source }}</div>
        </div>

        <div class="std-modal__footer">
          <label class="std-modal__check">
            <input v-model="applyDisplayName" type="checkbox" /> 표시 이름도 표준 이름으로
          </label>
          <span class="std-modal__hint">
            {{ selectedTargets.length ? `이 속성 + ${selectedTargets.length}곳을 한 번에` : '이 속성만' }} 바꿉니다 · 영문 이름(name)은 표준 ID 로
          </span>
          <button v-if="std.standardMatch === 'confirmed'" class="btn danger" :disabled="saving" @click="revert">
            {{ std.standardBatchId ? '확정 되돌리기(같이 바뀐 곳까지)' : '확정 되돌리기' }}
          </button>
          <button class="btn" @click="emit('close')">취소</button>
          <button class="btn primary" :disabled="!picked || saving" @click="apply">
            {{ saving ? '적용 중…' : selectedTargets.length ? `확정 + ${selectedTargets.length}곳` : '이 표준으로 확정' }}
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.std-modal__backdrop { position: fixed; inset: 0; background: rgba(0, 0, 0, 0.45); display: flex; align-items: center; justify-content: center; z-index: 10050; }
.std-modal { width: min(820px, 94vw); max-height: 84vh; display: flex; flex-direction: column; border-radius: 10px; border: 1px solid var(--color-border); background: var(--color-bg-secondary); overflow: hidden; }
.std-modal__header { display: flex; justify-content: space-between; align-items: center; padding: 10px 12px; border-bottom: 1px solid var(--color-border); background: var(--color-bg-tertiary); }
.std-modal__title { font-size: 0.8rem; font-weight: 700; color: var(--color-text-bright); }
.std-modal__close { border: none; background: transparent; color: var(--color-text-light); font-size: 1.1rem; cursor: pointer; }
.std-modal__body { padding: 10px 12px; overflow: auto; display: flex; flex-direction: column; gap: 8px; font-size: 0.75rem; color: var(--color-text); }
.std-modal__now { color: var(--color-text-light); }
.std-modal__orig { color: var(--color-text-light); }
.std-modal__orig b { color: var(--color-text-bright); }
.std-modal__now--confirmed { color: var(--color-text); padding: 6px 8px; border: 1px solid var(--color-border); border-radius: 6px; background: var(--color-bg-tertiary); }
.std-modal__tag { display: inline-block; margin-right: 6px; padding: 0 6px; border-radius: 8px; font-size: 0.66rem; background: color-mix(in srgb, var(--color-accent, #3b82f6) 22%, transparent); color: var(--color-text-bright); }
.std-modal__tag--sm { margin: 0 0 0 6px; }
.std-modal__listlabel { font-weight: 700; color: var(--color-text-bright); margin-top: 2px; }
.std-modal__table tbody tr.current td { font-weight: 700; }
.std-modal__note { color: var(--color-text-light); }
.std-modal__search { display: flex; gap: 6px; }
.std-modal__input { flex: 1; padding: 5px 8px; border: 1px solid var(--color-border); border-radius: 6px; background: var(--color-bg); color: var(--color-text); font-size: 0.75rem; }
.std-modal__error { color: var(--color-danger, #e5484d); }
.std-modal__table { width: 100%; border-collapse: collapse; }
.std-modal__table th, .std-modal__table td { padding: 4px 6px; border-bottom: 1px solid var(--color-border); text-align: left; white-space: nowrap; }
.std-modal__table tbody tr { cursor: pointer; }
.std-modal__table tbody tr:hover { background: var(--color-bg-tertiary); }
.std-modal__table tbody tr.picked { background: color-mix(in srgb, var(--color-accent, #3b82f6) 20%, transparent); }
.std-modal__table tbody tr.inactive { opacity: 0.45; cursor: not-allowed; }
.std-modal__mono { font-family: var(--font-mono, monospace); }
.std-modal__source { color: var(--color-text-light); font-size: 0.68rem; }
.std-modal__footer { display: flex; align-items: center; gap: 8px; padding: 8px 12px; border-top: 1px solid var(--color-border); }
.std-modal__check { display: flex; align-items: center; gap: 4px; font-size: 0.72rem; }
.std-modal__hint { flex: 1; color: var(--color-text-light); font-size: 0.68rem; }
.std-modal__widened { color: var(--color-text-light); }
.std-modal__targets { border: 1px solid var(--color-border); border-radius: 8px; padding: 8px 10px; display: flex; flex-direction: column; gap: 4px; }
.std-modal__targets-head { font-weight: 700; color: var(--color-text-bright); }
.std-modal__target { display: grid; grid-template-columns: 18px minmax(120px, 1fr) minmax(140px, 1.3fr) minmax(160px, 1.6fr); gap: 6px; align-items: center; cursor: pointer; }
.std-modal__tparent { color: var(--color-text-light); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.std-modal__tname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.std-modal__muted { color: var(--color-text-light); font-size: 0.68rem; }
.btn { border: 1px solid var(--color-border); background: var(--color-bg); color: var(--color-text); padding: 5px 12px; border-radius: var(--radius-sm, 6px); font-size: 0.72rem; line-height: 1.2; cursor: pointer; white-space: nowrap; transition: background 0.15s, border-color 0.15s; }
.btn:hover:not(:disabled) { background: var(--color-bg-tertiary); border-color: var(--color-text-light); }
.btn:disabled { opacity: 0.45; cursor: not-allowed; }
.btn.primary { background: var(--color-accent, #3b82f6); border-color: var(--color-accent, #3b82f6); color: #fff; font-weight: 600; }
.btn.primary:hover:not(:disabled) { background: color-mix(in srgb, var(--color-accent, #3b82f6) 85%, #fff); border-color: transparent; }
.btn.danger { border-color: rgba(255, 107, 107, 0.35); background: rgba(255, 107, 107, 0.12); color: #ff6b6b; }
.btn.danger:hover:not(:disabled) { background: rgba(255, 107, 107, 0.22); border-color: rgba(255, 107, 107, 0.5); }
.std-modal__close:hover { color: var(--color-text-bright); }
</style>
