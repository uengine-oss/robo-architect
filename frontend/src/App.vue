<script setup>
import { shouldAskProjectHome } from '@/app/codeEntry'
import { onMounted, onUnmounted, ref, computed, markRaw, provide, watch, nextTick } from 'vue'
import { loadServerFeatures } from '@/app/featureVisibility'
import SideRail from '@/app/layout/SideRail.vue'
import TopBar from '@/app/layout/TopBar.vue'
import NavigatorPanel from '@/features/navigator/ui/NavigatorPanel.vue'
import CanvasWorkspace from '@/features/canvas/ui/CanvasWorkspace.vue'
// 043 — 'Big picture' 뷰 비활성화: import 제거(파일은 보존).
// import BigPicturePanel from '@/features/canvas/ui/BigPicturePanel.vue'
import AggregatePanel from '@/features/canvas/ui/AggregatePanel.vue'
import EventModelingPanel from '@/features/eventModeling/ui/EventModelingPanel.vue'
import RequirementsPanel from '@/features/requirements/ui/RequirementsPanel.vue'
import ChangesRootPanel from '@/features/requirements/ui/ChangesRootPanel.vue'
import ProposalsPanel from '@/features/proposals/ui/ProposalsPanel.vue'
import ClaudeCodeWorkspace from '@/features/claudeCode/ui/ClaudeCodeWorkspace.vue'
import TemplatePanel from '@/features/codeTemplates/ui/TemplatePanel.vue'
import BpmnPanel from '@/features/canvas/ui/BpmnPanel.vue'
// Analysis 탭 — robo-analyzer-frontend 를 Module Federation 으로 끼우는 래퍼.
import AnalysisPanel from '@/features/analysis/ui/AnalysisPanel.vue'
import { useNavigatorStore } from '@/features/navigator/navigator.store'
import { useThemeStore } from '@/app/theme.store'
import { useBpmnStore } from '@/features/canvas/bpmn.store'
// 040 — Proposal 임팩트 미리보기 오케스트레이션(앱 셸). 뷰어 스토어는 proposals 를
// 모르고, App 이 robo:open-preview 를 수신해 탭 전환 + preview 진입 + 포커스를 조율한다.
import { useAggregateViewerStore } from '@/features/canvas/aggregateViewer.store'
import { useProposalsStore } from '@/features/proposals/proposals.store'
import { useEventModelingStore } from '@/features/eventModeling/eventModeling.store'
// 043-fix — Command/Event 미리보기를 Design 캔버스에 투영(begin/endPreview) + 진입 요청 브리지.
import { useCanvasStore } from '@/features/canvas/canvas.store'
import { useCanvasPreviewRequestStore } from '@/features/canvas/canvasPreviewRequest.store'
import { enterPreview, exitPreview, usePreviewSession } from '@/app/previewSession'
import PreviewBanner from '@/app/ui/PreviewBanner.vue'
import ProjectGateBanner from '@/app/ui/ProjectGateBanner.vue'
import IngestionInterruptedBanner from '@/app/ui/IngestionInterruptedBanner.vue'
// 058 US1 — 실행 상태. 서비스 하나가 못 뜬 것을 **기능의 말로** 옮겨 보여 준다.
import RuntimeStatusBanner from '@/features/runtime-status/ui/RuntimeStatusBanner.vue'
import StartupGate from '@/features/runtime-status/ui/StartupGate.vue'
import { useRuntimeStore } from '@/features/runtime-status/runtime.store.js'
import { createLogger, newOpId } from '@/app/logging/logger'
// 032: desktop launcher gate — when running inside Electron the launcher
// view is shown until the user picks (Neo4j connection, project root) and
// the session identity is established. Web mode bypasses (session.entered
// starts true) so this gate is transparent to the existing SPA deployment.
import LauncherView from '@/features/desktop-launcher/LauncherView.vue'
import LoginView from '@/features/auth/ui/LoginView.vue'
import AuthGateNotice from '@/features/auth/ui/AuthGateNotice.vue'
import { useAuthStore } from '@/features/auth/auth.store.js'
import { useCollabStore } from '@/features/collab/collab.store.js'
import { emitDataChanged } from '@/app/lifecycle/dataLifecycle'
import { useSessionStore } from '@/features/desktop-launcher/stores/session-store.js'
// 034 US7 — 설계 미반영 User Story 식별 + 반영 프롬프트.
import DesignReflectPrompt from '@/features/requirements/ui/DesignReflectPrompt.vue'
import RequirementsIngestionModal from '@/features/requirementsIngestion/ui/RequirementsIngestionModal.vue'
import { useRequirementsStore } from '@/features/requirements/requirements.store'
// 041 — Design 측 헌장(Constitution) 관리. CanvasWorkspace(프로젝트 헌장)와
// BoundedContextNode(BC 헌장)가 robo:open-constitution 을 dispatch 하면 모달을 연다.
import ConstitutionEditor from '@/features/constitution/ui/ConstitutionEditor.vue'
import { customer } from '@/app/customer'

const navigatorStore = useNavigatorStore()
const themeStore = useThemeStore() // Initialize theme store
const bpmnStore = useBpmnStore()
const session = useSessionStore()
const runtime = useRuntimeStore()
const auth = useAuthStore()

/**
 * 부팅 때 `/api/auth/provider` 를 몇 번까지 물어볼지. 기본 300(≈5분)은
 * `desktop/src/main/backend.ts` 의 `READINESS_TIMEOUT_MS` 와 같은 값이다.
 *
 * 검사에서만 줄인다. 줄이면 게이트가 더 **빨리 닫히므로** 우회 수단이 아니다.
 */
function providerAttempts() {
  const override = Number(window.__ROBO_AUTH_PROVIDER_ATTEMPTS__)
  return Number.isFinite(override) && override >= 1 ? Math.min(override, 300) : 300
}

// 문을 열지 말지는 **스토어의 `gate`** 가 정한다(`auth.store.js`). 여기서 조건을
// 다시 쓰지 않는 이유: 전에는 이 자리에 한 줄로 펼쳐져 있었고, 그 한 줄이
// `auth.enforced` 를 boolean 으로 읽어 **인증 서버에 못 닿은 것을 "강제 꺼짐"
// 으로 해석했다.** 단위 시험이 닿지 않는 자리라 그대로 납품본까지 갔다.

// Tab state management — 시작 탭.
//
// 순서: ① 데스크톱 셸의 탭은 `?view=<탭>` 으로 원하는 화면에서 시작한다(desktop/src/main/tabs.ts)
//       ② 고객 확장이 정한 시작 탭 — 고객 판은 'Legacy'(그 판은 Proposals 를 감춰서, 그대로 두면 목록에 없는
//          탭으로 앱이 열린다. 작업 순서의 첫 단계이기도 하다: 레거시 분석 → 문서 업로드 → 프로세스 → 룰 매핑 → ES 승격)
//       ③ 코어 기본 'Proposals'.
const _startQuery = new URLSearchParams(window.location.search)
const _VIEWS = ['Legacy', 'Proposals', 'Stories', 'Process', 'Processes', 'Design', 'Data', 'Code', 'Template']
const activeTab = ref(_VIEWS.includes(_startQuery.get('view')) ? _startQuery.get('view') : (customer.shell.startTab || 'Proposals'))
// 셸 탭 제목 = 지금 보는 화면 (main 이 page-title-updated 로 탭 이름을 바꾼다)
const _VIEW_TITLE = { Legacy: '레거시', Proposals: '프로포절', Stories: '요구사항', Process: '프로세스', Processes: '프로세스', 'Event Modeling': '프로세스', Design: '설계', Data: '데이터', Code: '코드', Requirements: '요구사항', Aggregate: '데이터', Template: '템플릿' }
watch(activeTab, (v) => { document.title = _VIEW_TITLE[v] || 'Robo Architect' }, { immediate: true })

// Claude Code workdir state — hydrated from localStorage so the inspector's
// source viewer (feature 029) can resolve ImplementationFile paths even
// when the user hasn't visited the Claude Code tab this session.
const claudeCodeWorkdir = ref((() => {
  try { return localStorage.getItem('claude_code_workspace_root') || '' } catch { return '' }
})())

// Provide activeTab and Claude Code controls to child components
provide('activeTab', activeTab)
// 029 — InspectorPanel needs the workspace root to render source files
// attached to design elements via [:IMPLEMENTED_IN]. Provide the ref so
// the value stays reactive when the user picks a new project home.
provide('claudeCodeWorkdir', claudeCodeWorkdir)
provide('openClaudeCode', (workdir, command = null, opts = {}) => {
  // 멀티 세션(039): proposal worktree는 독립 세션으로 열고, claudeCodeWorkdir(메인
  // 프로젝트 루트 = 새 proposal의 기본 projectRoot)는 건드리지 않는다.
  // 메인 프로젝트 흐름(Changes/Inspector/마법사)만 claudeCodeWorkdir를 갱신한다.
  const nextWorkdir = workdir || ''
  const isProposal = !!opts.proposalId
  if (!isProposal) {
    claudeCodeWorkdir.value = nextWorkdir
  }
  activeTab.value = 'Code'
  // Dispatch a custom event that ClaudeCodeWorkspace listens for.
  // Using CustomEvent bypasses the KeepAlive/dynamic-component ref issue.
  nextTick(() => {
    window.dispatchEvent(new CustomEvent('claude-terminal-open', {
      detail: {
        workdir: nextWorkdir,
        command: command || null,
        label: opts.label || opts.proposalId || null,
        proposalId: opts.proposalId || null,
        kind: isProposal ? 'proposal' : 'main',
        // 재구현: 기존 세션을 종료하고 새 셀로 다시 시작.
        restart: !!opts.restart,
      },
    }))
  })
})

// Map tab names to components
// 043 — 'Big picture' 비활성화(탭 매핑 제거). 'Process'(BPM)·'Processes'(Event Modeling)는
// 상단에선 하나의 'Process' 탭(서브토글)로 보이되 activeTab 값은 둘 유지 → 네비/캔버스/상단바
// 등 activeTab 기준 동작이 그대로 전환된다(TopBar 서브토글이 'Process'⇄'Processes'로 바꿈).
const tabComponents = {
  'Legacy': markRaw(AnalysisPanel),
  'Changes': markRaw(ChangesRootPanel),
  'Proposals': markRaw(ProposalsPanel),
  'Stories': markRaw(RequirementsPanel),
  'Process': markRaw(BpmnPanel),
  'Processes': markRaw(EventModelingPanel),
  'Design': markRaw(CanvasWorkspace),
  'Data': markRaw(AggregatePanel),
  'Code': markRaw(ClaudeCodeWorkspace),
  // Template — 템플릿 기반 코드 생성. Code 탭(Claude Code TUI)과 별개다.
  'Template': markRaw(TemplatePanel),
  // 하위 호환 (내부 이벤트가 구 이름을 dispatch하는 경우)
  'Event Modeling': markRaw(EventModelingPanel),
  'Requirements': markRaw(RequirementsPanel),
  'Aggregate': markRaw(AggregatePanel),
}

// Cross-component tab switching (HybridEventStormingPanel → Event Modeling)
function _onSwitchTab(e) {
  const target = e?.detail
  if (typeof target === 'string' && tabComponents[target]) {
    activeTab.value = target
  }
}

// 041 — Design 측 헌장(Constitution) 편집기 오케스트레이션. { scope, bcId?, interview? }
const constitutionEditor = ref(null) // null | { scope, bcId, interview }
function _onOpenConstitution(e) {
  const d = e?.detail || {}
  if (d.scope === 'BOUNDED_CONTEXT' && !d.bcId) return
  // interview:true → Plan 게이트가 곧장 인터뷰 화면으로 진입하도록 요청한 경우.
  // proposalId → 인터뷰가 Claude Code 로 이 제안을 먼저 분석해 추천을 만든다.
  constitutionEditor.value = { scope: d.scope || 'PROJECT', bcId: d.bcId || null, interview: !!d.interview, proposalId: d.proposalId || null }
}
// 헌장이 저장/생성되면 의존 화면(Proposal Plan 게이트 등)이 재시도할 수 있게 앱 이벤트로 알린다.
function _onConstitutionSaved(payload) {
  window.dispatchEvent(new CustomEvent('robo:constitution-saved', { detail: payload || {} }))
}

// 040 — Proposal 임팩트 '열기' 오케스트레이션.
const aggregateViewer = useAggregateViewerStore()
const proposalsStore = useProposalsStore()
const eventModeling = useEventModelingStore()
// 043-fix — Design 캔버스 미리보기.
const canvasStore = useCanvasStore()
const canvasPreviewRequest = useCanvasPreviewRequestStore()
const VIEWER_TO_TAB_LOCAL = { data: 'Data', design: 'Design', process: 'Process', processes: 'Processes' }

// nodeLabel → eventModeling selectItem 타입.
function _emTypeFromLabel(label) {
  const map = { ReadModel: 'readmodel', Event: 'event', Command: 'command', UI: 'ui', Journey: 'event', EventModel: 'event' }
  return map[label] || null
}

async function _onOpenPreview(e) {
  const d = e?.detail
  if (!d || !d.viewer) return
  const tab = VIEWER_TO_TAB_LOCAL[d.viewer]
  if (!tab) return

  // 미리보기 세션 진입(앱 셸 상태) — 뷰어 스토어 fetch 가 preview 소스로 분기된다.
  enterPreview({
    proposalId: d.proposalId,
    viewer: d.viewer,
    baseUrl: `/api/proposals/${d.proposalId}/preview`,
    label: d.label || d.proposalId,
    title: d.title || '',
    targetNodeId: d.targetNodeId || null,
    bcId: d.bcId || null,
    bcIds: d.bcIds || (d.bcId ? [d.bcId] : []),
    full: !!d.full,
    notice: d.notice || null,
  })

  // B-4 ⑧ — 좌측 탐색기도 같은 미리보기를 본다(BC 마다 data 오버레이 full-tree · 읽기 전용 · 신규 배지).
  const navBcIds = d.bcIds || (d.bcId ? [d.bcId] : [])
  if (navBcIds.length) {
    navigatorStore.beginPreview(d.proposalId, navBcIds).catch(() => { /* best-effort */ })
  }

  activeTab.value = tab
  await nextTick()

  if (d.viewer === 'data') {
    // 라이브 상태 스냅샷 후 비우고(격리), preview 소스에서 오버레이 포커스 적재.
    // Data 뷰어는 Aggregate 단위로 포커스한다. Command/Event/VO 대상이면 targetNodeId 는
    // 자식 id 라 fetchAggregate 가 트리에서 못 찾으므로, 백엔드가 해소한 소유 Aggregate id 로
    // 포커스한다(없으면 targetNodeId fallback — Aggregate 대상은 둘이 동일).
    aggregateViewer.beginPreview()
    // 043-fix — Design 캔버스 인스펙터의 '어그리거트 디테일 보기' 진입은 포커스 후 Inspector 도
    // 자동으로 연다(d.openInspector). 일반 '열기'(OpenInViewerLink)는 미설정 → 기존 동작 유지.
    aggregateViewer.focusAggregate(d.aggregateId || d.targetNodeId, d.bcId, { openInspector: !!d.openInspector })
  } else if (d.viewer === 'processes') {
    // 라이브 이벤트모델을 읽기 전용으로 로드 후 대상 노드 포커스(US3-2).
    try { await eventModeling.fetchEventModeling() } catch { /* best-effort */ }
    try {
      const t = _emTypeFromLabel(d.nodeLabel)
      if (t && d.targetNodeId) await eventModeling.selectItem(d.targetNodeId, t)
    } catch { /* best-effort focus */ }
  } else if (d.viewer === 'design' && d.full && (d.bcIds || []).length) {
    // B-4 ⑧ 전체 미리보기 — 제안이 건드리는 BC 들을 모두 캔버스에 오버레이로 투영(포커스 없음).
    canvasPreviewRequest.request({
      proposalId: d.proposalId,
      bcIds: d.bcIds,
      full: true,
      title: d.title || '',
    })
  } else if (d.viewer === 'design' && d.bcId && d.targetNodeId) {
    // 043-fix — Command/Event 는 소속 BC 그래프를 Design 캔버스에 투영(오버레이)해 대상
    // 노드 포커스 + 인스펙터를 연다. CanvasWorkspace 가 이 요청을 소비(fetch→begin/대체→포커스).
    canvasPreviewRequest.request({
      proposalId: d.proposalId,
      bcId: d.bcId,
      targetNodeId: d.targetNodeId,
      nodeLabel: d.nodeLabel || '',
      title: d.title || '',
    })
  }
  // 그 외 design/process(UI/Screen 등): 라이브 뷰어를 읽기 전용 맥락으로 연다(인텐트가 신규
  // 생성하는 일이 드물어 오버레이 없음 — research D5). 탭 전환 + 배너 + mutation 가드로 충분.
}

function _onOpenPreviewFailed(e) {
  const d = e?.detail
  if (!d) return
  window.alert(`열기 불가: ${d.reason || '미리보기로 표현할 수 없는 항목입니다.'}`)
}

// 배너 '닫기' → 미리보기 종료 시 뷰어 라이브 상태 복원(US2 잔존물 0).
function _onPreviewExit(e) {
  const viewer = e?.detail?.viewer
  navigatorStore.endPreview()
  if (viewer === 'data') aggregateViewer.endPreview()
  // 043-fix — Design 캔버스도 스냅샷 복원(잔존물 0).
  else if (viewer === 'design') canvasStore.endPreview()
}

// 040 — Chat 편집(modelModifier)이 제안 diff 에 반영된 뒤 갱신 트리를 뷰어에 적용.
// 043-fix — 뷰어별로 분기한다. Data 뷰어는 백엔드가 돌려준 갱신 트리를 그대로 적용하지만,
// Design 뷰어는 그 트리가 Data 형태라 캔버스에 쓸 수 없다 → 같은 미리보기 요청을 재발행해
// 갱신된 tacticalDiff 로부터 design-preview 그래프를 다시 가져와 캔버스를 즉시 재렌더한다.
function _onPreviewUpdated(e) {
  const tree = e?.detail?.tree
  const ps = usePreviewSession()
  if (ps.viewer === 'design') {
    if (ps.proposalId && ps.bcId && ps.targetNodeId) {
      canvasPreviewRequest.request({
        proposalId: ps.proposalId,
        bcId: ps.bcId,
        targetNodeId: ps.targetNodeId,
        nodeLabel: '',
        title: ps.title || '',
        // 043-fix: 적용 후 갱신은 캔버스만 다시 그리고 인스펙터로 패널을 빼앗지 않는다 —
        // 사용자가 Chat 패널에 그대로 머물러 "…반영했습니다" 메시지를 보게 한다.
        keepPanel: true,
      })
    }
    return
  }
  if (tree) aggregateViewer.applyPreviewTree(tree)
}

// 040 — 미리보기 편집으로 Proposal.tacticalDiff 가 갱신되면, 열려 있는 Proposal 상세
// (Impact Map·Diff)가 다시 클릭하지 않아도 최신화되도록 currentProposal 을 재적재한다.
function _onProposalDiffChanged(e) {
  const proposalId = e?.detail?.proposalId
  if (proposalId && proposalsStore.currentProposal?.id === proposalId) {
    proposalsStore.fetchProposal(proposalId)
  }
}

// Accept/Revoke/RetryMerge 는 그래프를 대량으로 바꾼다(accept 실측: 2 → 530 노드).
// 이때 설계 스토어를 재조회하지 않으면 사용자가 새로고침하기 전까지 Data/Process 탭이
// 변경 전 상태(빈 화면 또는 삭제된 노드)를 계속 보여준다. revoke 는 더 위험하다 —
// 이미 지워진 노드가 화면에 남아 클릭 시 오류가 난다.
async function _onGraphInvalidated(e) {
  const reason = e?.detail?.reason || 'unknown'
  try {
    await Promise.allSettled([
      aggregateViewer.fetchAllAggregates(),
      eventModeling.refreshKeepingSelection(),
      // 좌측 Navigator 는 Proposal·Design 탭이 공유하는 패널이다. 이걸 빼면
      // accept 로 BC/Aggregate 가 늘어도 좌측 트리는 그대로 남는다.
      navigatorStore.refreshAll({ trigger: `graph-invalidated:${reason}` }),
    ])
    log.info('graph_invalidated', 'Design stores refetched after a graph-wide change.', {
      reason, proposalId: e?.detail?.proposalId || null,
    })
  } catch (err) {
    // 재조회 실패가 accept/revoke 자체를 되돌리지는 않는다 — 로그만 남긴다.
    log.warn('graph_invalidate_failed', 'Design store refetch failed after a graph change.', {
      reason, error: String(err),
    })
  }
}

const currentComponent = computed(() => tabComponents[activeTab.value])

// 레일에서 화면을 고를 때 — Code 는 프로젝트 홈(코드 폴더)이 있어야 연다(TopBar 와 같은 규칙).
// 12-01: 프로포절 진행 중이면 홈이 없어도 코드 탭(샌드박스)으로 — 규칙은 app/codeEntry.js
async function onRailSelect(tab) {
  if (tab === 'Code' && await shouldAskProjectHome()) {
    window.dispatchEvent(new CustomEvent('robo:open-prd'))
    return
  }
  activeTab.value = tab
}

// 034 US7 — Event Modeling / Design 탭 진입 시 설계 미반영 User Story를 감지해
// "설계에 반영하시겠습니까?" 프롬프트를 띄운다. (생성 오케스트레이션은 후속.)
const requirementsStore = useRequirementsStore()
const designPending = ref(null) // PendingUS[] | null
const suppressDesignPrompt = ref(false) // 이번 세션 동안 묻지 않기
// 034 US7 — 설계 갭 메우기를 기존 인제스천 진행 UI로 표시.
const designIngestModalOpen = ref(false)
const designIngestSessionId = ref('')
watch(activeTab, async (tab) => {
  if (tab !== 'Processes' && tab !== 'Event Modeling' && tab !== 'Design') return
  if (suppressDesignPrompt.value || designPending.value || designIngestModalOpen.value) return
  try {
    const res = await requirementsStore.fetchPendingDesign()
    if (res?.pending?.length) designPending.value = res.pending
  } catch {
    /* advisory only — never block tab navigation */
  }
})
async function onDesignReflectConfirm() {
  const ids = (designPending.value || []).map((p) => p.userStoryId)
  designPending.value = null
  if (!ids.length) return
  try {
    // 기존 인제스천 설계 단계(events→aggregate→command→readmodel)를 이 US들에 실행.
    const { session_id } = await requirementsStore.requestDesignForUserStories(ids)
    // 기존 인제스천 진행 다이얼로그 + SSE 루프를 그대로 재사용해 진행 표시.
    designIngestSessionId.value = session_id
    designIngestModalOpen.value = true
  } catch (e) {
    window.alert(`설계 반영 시작 실패: ${e?.message || e}`)
  }
}
function onDesignReflectDismiss() {
  designPending.value = null
}
function onDesignReflectDontAsk() {
  suppressDesignPrompt.value = true
  designPending.value = null
}

// Navigator panel resize state
const navigatorWidth = ref(320)
const isResizingNavigator = ref(false)
const isNavigatorCollapsed = ref(false)
const savedNavigatorWidth = ref(320) // Store width when collapsing

function startResizeNavigator(e) {
  isResizingNavigator.value = true
  e.preventDefault()
  document.addEventListener('mousemove', onResizeNavigator)
  document.addEventListener('mouseup', stopResizeNavigator)
}

function onResizeNavigator(e) {
  if (!isResizingNavigator.value) return
  const next = Math.round(e.clientX)
  navigatorWidth.value = Math.max(200, Math.min(500, next))
  try {
    localStorage.setItem('navigator_panel_width', String(navigatorWidth.value))
  } catch {}
}

function stopResizeNavigator() {
  isResizingNavigator.value = false
  document.removeEventListener('mousemove', onResizeNavigator)
  document.removeEventListener('mouseup', stopResizeNavigator)
}

function toggleNavigator() {
  if (isNavigatorCollapsed.value) {
    // Expand: restore saved width
    navigatorWidth.value = savedNavigatorWidth.value
    isNavigatorCollapsed.value = false
  } else {
    // Collapse: save current width and set to 0
    savedNavigatorWidth.value = navigatorWidth.value
    navigatorWidth.value = 0
    isNavigatorCollapsed.value = true
  }
  try {
    localStorage.setItem('navigator_collapsed', String(isNavigatorCollapsed.value))
    localStorage.setItem('navigator_panel_width', String(savedNavigatorWidth.value))
  } catch {}
}

const log = createLogger({ scope: 'App' })
const appInstanceId = newOpId('app')

function getNavigatorSnapshot() {
  return {
    contextsCount: navigatorStore.contexts?.length ?? 0,
    unassignedUserStoriesCount: navigatorStore.userStories?.length ?? 0,
    contextTreesCount: navigatorStore.contextTrees ? Object.keys(navigatorStore.contextTrees).length : 0,
    navigatorLoading: !!navigatorStore.loading,
    navigatorError: navigatorStore.error ?? null
  }
}


// 같은 프로젝트를 보는 다른 창의 변경을 받아 `robo:data-changed` 에 얹는다.
// 프로젝트를 바꾸면 보는 대상도 바뀐다 — 안 바꾸면 남의 프로젝트 알림에
// 내 화면이 반응한다.
const collab = useCollabStore()
// **신원을 알기 전에는 열지 않는다.** 스트림이 먼저 열리면, 내가 쓴 변경이
// 돌아왔을 때 그게 내 것인지 몰라서 내 화면을 스스로 다시 그린다 — 편집
// 중이던 선택과 펼침이 접힌다.
//
// 기다리는 값이 `checking` 이 아니라 `status` 인 이유: `checking` 은 확인이
// **시작되기 전에도** false 다. 그걸로 막으면 아무것도 안 막힌다.
// **첫 프로젝트가 정해지면 한 번 다시 읽는다.**
//
// 화면들은 `onMounted` 에서 한 번 읽는다. 그런데 그 시점에는 아직
//   ① 토큰 검증(`auth.refresh`)이 안 끝났거나          → 401
//   ② 프로젝트가 안 정해졌다(`/api/projects` 응답 전)   → 403
// 둘 다 비동기라 **네비게이터의 첫 조회가 먼저 나간다.** 2026-09-28 실측:
//
//     07:29:23  GET /api/contexts                403
//     07:29:23  GET /api/ingest/hybrid/sessions  403
//     07:29:23  GET /api/projects                200   ← 프로젝트는 이 뒤에 정해진다
//
// 그리고 **아무도 다시 읽지 않는다.** 데이터 버스는 인제스천 완료·초기화에만
// 울리기 때문이다. 그래서 앱을 다시 켜면 트리가 빈 채로 남고, 사용자가 무언가
// 건드려야 그제서야 채워진다 — "재실행하면 process·design 이 조회가 안 된다".
//
// `projects.store.load()` 의 "첫 진입이라 아직 아무 데이터도 안 읽었다" 는 주석이
// 이 전제를 틀리게 적고 있었다. 읽었고, 403 이었다.
//
// **프로젝트를 바꾸는 경우는 여기서 다루지 않는다** — `select()` 가
// `location.reload()` 로 통째로 다시 띄운다. 여기는 **처음 정해지는 순간** 한 번뿐이다.
let firstProjectSeen = false
watch(
  // 게이트가 열렸을 때만 센다. 같은 판정을 여기서 다시 쓰지 않는다 — 전에는
  // 이 조건이 위 게이트와 따로 적혀 있어서, 한쪽을 고치면 다른 쪽이 남았다.
  () => auth.gate === 'open' && auth.projectGraph,
  (graph) => {
    if (graph) {
      collab.watch(graph)
      if (!firstProjectSeen) {
        firstProjectSeen = true
        emitDataChanged('project-ready')
      }
    } else {
      collab.close()
    }
  },
  { immediate: true },
)
onUnmounted(() => collab.close())

// 실행 상태 구독은 **게이트보다 먼저** 켠다 — 로그인도 런처도 백엔드가 떠야 하는데,
// 안 뜬 이유를 말해 줄 수 있는 것이 이 구독뿐이다. 브라우저 모드면 스스로 빠진다.
runtime.start()
onUnmounted(() => runtime.stop())

onMounted(async () => {
  // 인증 설정을 먼저 읽고, 저장된 토큰이 아직 쓸 만한지 확인한다.
  //
  // Electron opens the renderer while Docker and the packaged API are still
  // starting. Keep asking until the API is ready; a single early failure used
  // to leave `provider` null for the whole session and silently bypass login.
  //
  // **예산을 백엔드 쪽 한도에 맞춘다.** 60초였는데 `backend.ts` 는 첫 기동에
  // 최대 5분을 준다(`READINESS_TIMEOUT_MS`) — 그래서 60초는 "못 닿았다" 를
  // 너무 일찍 선언했다. 전에는 그게 곧 로그인 우회였으므로 치명적이었고, 지금은
  // 게이트가 닫히는 쪽이라 안전하지만 그래도 거짓 실패를 보여줄 이유가 없다.
  //
  // `__ROBO_AUTH_PROVIDER_ATTEMPTS__` 는 검사용 이음새다. **이 값으로 문을 열 수는
  // 없다** — 줄이면 "닿지 못했다" 를 더 빨리 말하게 되고, 그건 게이트를 *닫는*
  // 쪽이다. 없으면 이 화면을 확인하려고 5분을 기다려야 한다.
  auth
    .loadProvider({ attempts: providerAttempts(), delayMs: 1000 })
    .then(() => auth.refresh())
    // 망마다 끄는 기능(Figma) — 서버가 늦게 뜨면 provider 와 함께 다시 읽는다
    .then(() => loadServerFeatures())
  loadServerFeatures()
  // 페이지를 연 때 고른 프로젝트가 없거나 이 서버에 없는 것이면 /api/features 가 403 이라
  // 망마다 켜는 기능(표준항목 등)이 숨은 채로 남았다(12-16 예행). 프로젝트가 정해지면 다시 읽는다.
  watch(() => auth.projectGraph, (g) => { if (g) loadServerFeatures() })

  // Load saved navigator width and collapsed state
  try {
    const v = Number(localStorage.getItem('navigator_panel_width'))
    if (Number.isFinite(v) && v >= 200) {
      savedNavigatorWidth.value = v
      navigatorWidth.value = v
    }
    const collapsed = localStorage.getItem('navigator_collapsed')
    if (collapsed === 'true') {
      isNavigatorCollapsed.value = true
      navigatorWidth.value = 0
    }
  } catch {}

  // Rehydrate hybrid session at the app level so BPMN canvas is ready the
  // moment the BPMN tab mounts (regardless of which tab the user refreshes on).
  // **캐시가 있을 때만 부르면 안 된다.** 세션 아이디는 브라우저에만 있던
  // 값이라, 다른 기기·새 창·다른 프로젝트에서는 비어 있다. 그때 건너뛰면
  // graph 에 BPM 이 있는데도 Process 탭이 빈 화면이 된다. 스토어가 graph 에
  // 물어보므로 조건 없이 부른다 — 없으면 조용히 no-session 으로 끝난다.
  bpmnStore.rehydrateHybrid().catch(() => { /* best-effort */ })

  // Listen for cross-component tab switch requests
  window.addEventListener('robo:switch-tab', _onSwitchTab)
  // 셸 홈의 「프로젝트 헌장」 카드 → ?constitution=1 : 헌장 편집기를 바로 연다
  if (_startQuery.get('constitution') === '1') {
    constitutionEditor.value = { scope: 'PROJECT', bcId: null, interview: false, proposalId: null }
  }
  // 040 — Proposal 임팩트 미리보기 열기/실패/종료
  window.addEventListener('robo:open-preview', _onOpenPreview)
  window.addEventListener('robo:open-preview-failed', _onOpenPreviewFailed)
  window.addEventListener('robo:preview-exit', _onPreviewExit)
  window.addEventListener('robo:preview-updated', _onPreviewUpdated)
  // 041 — Design 측 헌장 편집기 열기
  window.addEventListener('robo:open-constitution', _onOpenConstitution)
  window.addEventListener('robo:proposal-diff-changed', _onProposalDiffChanged)
  // Accept/Revoke/RetryMerge → 설계 스토어 재조회
  window.addEventListener('robo:graph-invalidated', _onGraphInvalidated)

  log.info('app_mounted', 'App mounted; core layout components are ready.', {
    appInstanceId,
    envMode: (() => {
      try { return import.meta?.env?.MODE } catch { return undefined }
    })(),
    initial: {
      navigator: getNavigatorSnapshot()
    }
  })
})

onUnmounted(() => {
  stopResizeNavigator()
  window.removeEventListener('robo:switch-tab', _onSwitchTab)
  window.removeEventListener('robo:open-preview', _onOpenPreview)
  window.removeEventListener('robo:open-preview-failed', _onOpenPreviewFailed)
  window.removeEventListener('robo:preview-exit', _onPreviewExit)
  window.removeEventListener('robo:preview-updated', _onPreviewUpdated)
  window.removeEventListener('robo:open-constitution', _onOpenConstitution)
  window.removeEventListener('robo:proposal-diff-changed', _onProposalDiffChanged)
  window.removeEventListener('robo:graph-invalidated', _onGraphInvalidated)
})
</script>

<template>
  <!-- 032: launcher gate. In Electron mode, block the rest of the app until
       the user has completed the launcher hand-off (connection + project
       root + identity). In web mode session.entered is true from the start,
       so the entire branch is unreachable and the existing SPA renders as-is. -->
  <!-- 인증 게이트. 런처보다 앞에 둔다 — 누구인지 모르는 채로 연결을 고르게 할
       이유가 없다. **모르는 동안도 앞에 둔다**: 확인 중이거나 인증 서버에 닿지
       못했으면 런처도 작업화면도 그리지 않는다. -->
  <!-- 058 US1 — 쓸 수 있는 기능이 **하나도 없을 때만** 가린다. 하나라도 열려
       있으면 배너로 내려간다. 멀쩡한 기능까지 막으면 고장 하나가 앱을 세운다. -->
  <StartupGate />
  <AuthGateNotice v-if="auth.gate === 'checking' || auth.gate === 'unreachable'"
                  :state="auth.gate" />
  <LoginView v-else-if="auth.gate === 'login'" />
  <LauncherView v-else-if="session.isDesktop && !session.entered" />
  <div v-else class="app-shell">
  <!-- 통합 P4 — lite 셸: 화면 전환은 왼쪽 레일, 위는 슬림 TopBar(프로젝트 · 함께 보는 사람 · 사용자 메뉴). -->
  <SideRail
    :active-tab="activeTab"
    @update:active-tab="onRailSelect"
  />
  <div class="app-container">
    <TopBar
      :active-tab="activeTab"
      @update:active-tab="activeTab = $event"
    />
    <!-- 프로젝트를 안 골랐거나 권한이 없을 때. 화면마다 403 을 해석하지 않는다. -->
    <ProjectGateBanner />
    <!-- 적재가 중단된 채 끝났을 때. **지우기는 이미 일어났고** 말해 줄 사람은
         죽었으므로, 기록은 Postgres 에 있고 사람이 닫을 때까지 남는다. -->
    <IngestionInterruptedBanner />
    <!-- 058 US1 — 준비 안 된 서비스가 있을 때만 뜬다(멀쩡하면 아무것도 안 띄운다). -->
    <RuntimeStatusBanner />
    <!-- 040 — Proposal 임팩트 미리보기 식별 배너(활성 시에만 표시, FR-007) -->
    <PreviewBanner />
    <div class="main-content">
      <!-- 'Template' 도 제외 — 생성 결과 탐색기가 자기 트리를 갖는다.
           설계 네비게이터는 여기서 볼 것이 없다. -->
      <template v-if="activeTab !== 'Code' && activeTab !== 'Template' && activeTab !== 'Stories' && activeTab !== 'Changes' && activeTab !== 'Requirements' && activeTab !== 'Legacy'">
        <div class="navigator-wrapper" :style="{ width: isNavigatorCollapsed ? '0' : navigatorWidth + 'px' }">
          <NavigatorPanel
            v-show="!isNavigatorCollapsed"
            :style="{ width: navigatorWidth + 'px' }"
          />

          <!-- Navigator Toggle Button (always visible) -->
          <button
            class="navigator-toggle"
            :class="{ 'is-collapsed': isNavigatorCollapsed }"
            @click="toggleNavigator"
            :title="isNavigatorCollapsed ? '네비게이터 펼치기' : '네비게이터 접기'"
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <polyline v-if="isNavigatorCollapsed" points="9 18 15 12 9 6"></polyline>
              <polyline v-else points="15 18 9 12 15 6"></polyline>
            </svg>
          </button>
        </div>

        <!-- Navigator Resizer (hover only) -->
        <div
          v-if="!isNavigatorCollapsed"
          class="navigator-resizer"
          @mousedown="startResizeNavigator"
          title="드래그하여 패널 너비 조절"
        ></div>
      </template>

      <!-- Tab Panel Container -->
      <div class="tab-panel-container">
        <KeepAlive>
          <component
            :is="currentComponent"
            :key="activeTab"
            v-bind="activeTab === 'Code' ? { workdir: claudeCodeWorkdir } : {}"
          />
        </KeepAlive>
      </div>
    </div>

    <!-- 034 US7 — 설계 미반영 User Story 반영 프롬프트 -->
    <DesignReflectPrompt
      v-if="designPending"
      :pending="designPending"
      @confirm="onDesignReflectConfirm"
      @dismiss="onDesignReflectDismiss"
      @dont-ask="onDesignReflectDontAsk"
    />
    <!-- 설계 갭 메우기 진행 — 기존 인제스천 진행 다이얼로그/SSE 재사용 -->
    <RequirementsIngestionModal
      v-model="designIngestModalOpen"
      :attach-session-id="designIngestSessionId"
      @complete="designIngestSessionId = ''"
    />

    <!-- 041 — Design 측 헌장(Constitution) 편집기 (프로젝트 / BC) -->
    <ConstitutionEditor
      v-if="constitutionEditor"
      :scope="constitutionEditor.scope"
      :bcId="constitutionEditor.bcId"
      :autoInterview="constitutionEditor.interview"
      :proposalId="constitutionEditor.proposalId"
      @saved="_onConstitutionSaved"
      @close="constitutionEditor = null"
    />
  </div>
  </div>
</template>

<style scoped>
.navigator-toggle {
  width: 20px;
  height: 40px;
  display: flex;
  align-items: center;
  justify-content: center;
  background: transparent;
  border: none;
  color: var(--color-text-light);
  cursor: pointer;
  transition: all 0.15s ease;
  flex-shrink: 0;
  z-index: 10;
  position: absolute;
  top: 0;
  right: 0;
  padding: 0;
}

.navigator-toggle:hover {
  background: transparent;
  color: var(--color-text);
}

.navigator-toggle.is-collapsed:hover {
  background: var(--color-bg-tertiary);
  color: var(--color-text);
  border-color: var(--color-accent);
}

.navigator-toggle.is-collapsed {
  right: auto;
  left: 0;
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-radius: 0 6px 6px 0;
}

.navigator-resizer {
  width: 4px;
  cursor: col-resize;
  background: transparent;
  position: relative;
  flex-shrink: 0;
  transition: background 0.2s ease;
}

.navigator-resizer:hover {
  background: rgba(34, 139, 230, 0.3);
}

.main-content {
  position: relative;
}

/* 왼쪽 레일 + 오른쪽 화면 (Ontological Studio 와 같은 배치) */
.app-shell {
  display: flex;
  height: 100vh;
  width: 100vw;
  overflow: hidden;
}
.app-shell > .app-container {
  flex: 1;
  min-width: 0;
  width: auto;
}

.navigator-wrapper {
  position: relative;
  flex-shrink: 0;
  display: flex;
  align-items: stretch;
}

.tab-panel-container {
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  position: relative;
}
</style>

