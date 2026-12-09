<script setup>
import { computed, defineAsyncComponent, inject, nextTick, ref, watch } from 'vue'
import { useCanvasStore } from '@/features/canvas/canvas.store'
import { FIGMA_VISIBLE, FIGMA_OFF } from '@/app/featureVisibility'
import { useAggregateViewerStore } from '@/features/canvas/aggregateViewer.store'
import { useModelModifierStore } from '@/features/modelModifier/modelModifier.store'
import { useTerminologyStore } from '@/features/terminology/terminology.store'
import { NodeEditSchemas, normalizeNodeLabel, ProvisioningTypeOptions } from './inspectors/nodeEditSchema'
import PropertyEditorTable from './inspectors/PropertyEditorTable.vue'
import VoFieldsTable from './inspectors/VoFieldsTable.vue'
import ReadModelCQRSConfigModal from './ReadModelCQRSConfigModal.vue'
import GwtFieldInput from './GwtFieldInput.vue'
import InvariantEditor from '@/features/invariants/ui/InvariantEditor.vue'
import LockBanner from '@/features/collab/ui/LockBanner.vue'
import { useElementLock } from '@/features/collab/useElementLock'
import { useDataRefresh, useRemoteChanges } from '@/app/lifecycle/dataLifecycle'
import { createLogger, newOpId } from '@/app/logging/logger'
// 043-fix — Design 캔버스 미리보기 중 저장은 라이브(/api/chat/confirm)가 아니라 제안 diff 로.
import { isPreviewFor, usePreviewSession } from '@/app/previewSession'
import {
  parseHtmlWireframe,
  elementsToFigmaClipboard,
  copyToClipboard as copyFigmaToClipboard,
  getCachedSchema,
  cacheSchema,
  readClipboardHTML,
} from './figma'

// Open-Pencil federation components.
//
// FrameEditor is loaded synchronously: defineAsyncComponent + Suspense +
// KeepAlive made the second-and-later mounts crash with "Cannot destructure
// property 'type' of 'vnode' as it is null" / "Cannot set properties of null
// (setting '__vnode')". Each Suspense boundary held a stale promise from
// the prior mount; when the new key forced a fresh tree, Vue's reconciler
// patched into the now-dead Suspense subtree. Bundle size cost is
// negligible because the editor is loaded whenever the inspector opens.
import FrameEditor from 'open-pencil-fed/FrameEditor.vue'

const FramePreview = defineAsyncComponent(() => import('open-pencil-fed/FramePreview.vue'))
const FullPageEditor = defineAsyncComponent(() => import('open-pencil-fed/FullPageEditor.vue'))
const AIChatPanel = defineAsyncComponent(() => import('open-pencil-fed/AIChat.vue'))
// FramePreviewChat now resolves to a real federation component (a placeholder
// that delegates to FramePreview until spec-034's chat/Claude-IDE variant lands
// upstream). Previously this was aliased to FramePreview.vue because the file
// was missing (`de030de chore(034): WIP` added the import but not the file),
// which made the import path misleading and fragile.
const FramePreviewChat = defineAsyncComponent(() => import('open-pencil-fed/FramePreviewChat.vue'))

// 029 — read-only source viewer for ImplementationFile nodes drilled-down
// from Aggregate/Command/Event/ReadModel in the navigator. Reuses the
// Claude Code editor component (same CodeMirror + Tokyo Night palette).
const FileEditorPane = defineAsyncComponent(
  () => import('@/features/claudeCode/ui/FileEditorPane.vue'),
)

const props = defineProps({
  nodeId: {
    type: String,
    default: null
  },
  nodeData: {
    type: Object,
    default: null
  },
  initialTab: {
    type: String,
    default: 'properties' // 'properties' | 'preview'
  }
})

const emit = defineEmits(['close', 'updated', 'request-chat'])

// 열려 있는 동안 이 요소를 잡는다. 저장할 때 잠그면 이미 늦다 — 그때는 둘이
// 각자 고친 뒤라서 한쪽 작업이 사라진다. 못 잡으면 **읽기로 연다**(아예 못
// 열게 하면 옆 사람이 창을 켜 둔 채 자리를 비웠을 때 아무도 아무것도 못 한다).
const lockedElementId = computed(() => props.nodeId || props.nodeData?.id || null)
const { blockedBy: lockedByOther, editable: lockEditable, atRisk: lockAtRisk } =
  useElementLock(lockedElementId)

const canvasStore = useCanvasStore()
const aggregateViewerStore = useAggregateViewerStore()
const chatStore = useModelModifierStore()
const terminologyStore = useTerminologyStore()
const log = createLogger({ scope: 'InspectorPanel' })

// App-level tab state (provided by App.vue) — used to switch to the Aggregate tab.
const appActiveTab = inject('activeTab', null)
// 029 — workspace root for the active Claude Code project. Provided by App.vue.
// Used to render source files when an ImplementationFile node is opened.
const claudeCodeWorkdir = inject('claudeCodeWorkdir', ref(''))

// Currently viewing node index (for multiple selected nodes)
const viewingNodeIndex = ref(0)

// Get selected nodes from chat store
const selectedNodes = computed(() => {
  return chatStore.currentSelectedNodes || []
})

// Check if there are multiple selected nodes
const hasMultipleNodes = computed(() => selectedNodes.value.length > 1)

// Fetched node data from API (for nodes not on canvas)
const fetchedNodeData = ref(null)
const isLoadingNode = ref(false)
// 043-fix — 마지막으로 API fetch 를 시도한 nodeId(성공/실패 무관). node computed 가 Priority 4
// 에서 fetchNodeFromAPI 를 부수효과로 호출하는데, 404(미존재 노드: 예 Proposal 미리보기에만 있는
// CREATE 노드)면 fetchedNodeData 가 채워지지 않고 isLoadingNode 토글이 computed 를 재평가시켜
// 동일 nodeId 를 무한 재요청한다 → 404 로그 폭주. 이미 시도한 id 는 다시 fetch 하지 않는다.
const fetchAttemptedNodeId = ref(null)

// Fetch node details from API if not found on canvas
async function fetchNodeFromAPI(nodeId) {
  if (!nodeId || isLoadingNode.value) return null
  // 같은 nodeId 는 한 번만 시도한다(404 무한 재요청 방지). props.nodeId 가 바뀌면 watch 가 리셋.
  fetchAttemptedNodeId.value = nodeId

  try {
    isLoadingNode.value = true
    const response = await fetch(`/api/graph/expand-with-bc/${nodeId}`)
    if (!response.ok) {
      console.warn(`[InspectorPanel] Failed to fetch node ${nodeId}: ${response.status}`)
      return null
    }
    const data = await response.json()

    // expand-with-bc 응답: { nodes: [...], relationships: [...], bcContext: {...} }
    // 대상 노드 = nodes 중 요청한 ID와 일치하는 것 (첫 번째가 BC일 수 있음)
    const targetNode = data.nodes?.find(n => n.id === nodeId)
      || data.node  // fallback: node_details 형식
    if (!targetNode) return null

    const labels = targetNode.labels
    const nodeType = labels?.[0] || targetNode.type
    const bc = data.bcContext || data.boundedContext

    const vueFlowNode = {
      id: targetNode.id,
      type: nodeType?.toLowerCase() || 'unknown',
      data: {
        ...targetNode,
        type: nodeType,
        bcId: targetNode.bcId || bc?.id,
        bcName: targetNode.bcName || bc?.name,
      },
      position: { x: 0, y: 0 }
    }
    fetchedNodeData.value = vueFlowNode
    // fetch 완료 후 form 재초기화 (watch의 resetToNode보다 늦게 도착하므로)
    nextTick(() => resetToNode())
    return vueFlowNode
  } catch (error) {
    console.error(`[InspectorPanel] Error fetching node ${nodeId}:`, error)
    return null
  } finally {
    isLoadingNode.value = false
  }
}

const node = computed(() => {
  // Priority 1: Use nodeData prop if provided
  if (props.nodeData) {
    // If nodeData is already in VueFlow format, use it directly
    if (props.nodeData.id && props.nodeData.data) {
      return props.nodeData
    }
    // Otherwise, convert to VueFlow format
    return {
      id: props.nodeData.id,
      type: props.nodeData.type?.toLowerCase() || 'unknown',
      data: {
        ...props.nodeData,
        type: props.nodeData.type,
        name: props.nodeData.name,
        description: props.nodeData.description
      },
      position: { x: 0, y: 0 }
    }
  }
  
  // Priority 2: Find in canvas store
  if (props.nodeId) {
    const canvasNode = canvasStore.nodes.find(n => n.id === props.nodeId)
    if (canvasNode) return canvasNode
    
    // Priority 3: Use fetched node data if available
    if (fetchedNodeData.value?.id === props.nodeId) {
      return fetchedNodeData.value
    }
    
    // Priority 4: Fetch from API (async, will update when done)
    // 이미 시도한 id(특히 404)는 재요청하지 않는다 — isLoadingNode 토글로 인한 무한 루프 방지.
    if (!isLoadingNode.value && fetchAttemptedNodeId.value !== props.nodeId) {
      fetchNodeFromAPI(props.nodeId)
    }
  }
  
  // Priority 5: Use selected nodes from chat store (only if no nodeId/nodeData prop)
  if (!props.nodeId && !props.nodeData && selectedNodes.value.length > 0) {
    const selectedNode = selectedNodes.value[viewingNodeIndex.value] || selectedNodes.value[0]
    if (selectedNode) {
      // Convert to VueFlow node format if needed
      if (selectedNode.data) {
        return selectedNode
      }
      return {
        id: selectedNode.id,
        type: selectedNode.type?.toLowerCase() || 'unknown',
        data: {
          ...selectedNode,
          type: selectedNode.type,
          name: selectedNode.name,
          description: selectedNode.description
        },
        position: { x: 0, y: 0 }
      }
    }
  }
  
  return null
})

const nodeLabel = computed(() => {
  const n = node.value
  return normalizeNodeLabel(n?.data?.type || n?.type)
})

const schema = computed(() => {
  return NodeEditSchemas[nodeLabel.value]
})

function normalizeInspectorTab(tab, label) {
  if (tab === 'preview' && label === 'UI') return 'preview'
  if (tab === 'design' && label === 'UI') return 'design'
  if (tab === 'traceability') return 'traceability'
  return 'properties'
}

// ── Open-Pencil SceneGraph integration ──
const sceneGraphData = computed(() => {
  const n = node.value
  if (!n?.data?.sceneGraph) return null
  try {
    return typeof n.data.sceneGraph === 'string'
      ? JSON.parse(n.data.sceneGraph)
      : n.data.sceneGraph
  } catch { return null }
})

// Fix parentId/childIds in a serialized SceneGraph JSON (not a SceneGraph instance)
function fixSceneGraphParentage(sg) {
  if (!sg?.nodes || !sg.rootId) return
  const root = sg.nodes[sg.rootId]
  if (!root) return

  // Find first CANVAS page
  let pageId = null
  for (const cid of root.childIds || []) {
    if (sg.nodes[cid]?.type === 'CANVAS') { pageId = cid; break }
  }
  if (!pageId) return
  const page = sg.nodes[pageId]

  // Move FRAME nodes from root children to page children
  const rootChildren = [...(root.childIds || [])]
  for (const cid of rootChildren) {
    const child = sg.nodes[cid]
    if (child?.type === 'FRAME' && cid !== sg.rootId) {
      root.childIds = root.childIds.filter(id => id !== cid)
      if (!page.childIds.includes(cid)) page.childIds.push(cid)
      child.parentId = pageId
    }
  }

  // Fix parentId = "currentPage"
  for (const [nid, n] of Object.entries(sg.nodes)) {
    if (n.parentId === 'currentPage') {
      n.parentId = pageId
      if (!page.childIds.includes(nid)) page.childIds.push(nid)
    }
  }
}

const mainFrameId = computed(() => {
  const sg = sceneGraphData.value
  if (!sg?.nodes) return null
  const root = sg.nodes[sg.rootId]
  if (!root) return null

  // Find the page (CANVAS) ID
  let pageId = null
  for (const cid of root.childIds || []) {
    if (sg.nodes[cid]?.type === 'CANVAS') { pageId = cid; break }
  }

  // Strategy 1: Look in CANVAS.childIds for FRAME
  if (pageId) {
    const page = sg.nodes[pageId]
    for (const childId of page.childIds || []) {
      if (sg.nodes[childId]?.type === 'FRAME') return childId
    }
  }

  // Strategy 2: Look in root.childIds for FRAME (AI may place frames as direct root children)
  for (const cid of root.childIds || []) {
    const child = sg.nodes[cid]
    if (child?.type === 'FRAME' && cid !== sg.rootId) return cid
  }

  // Strategy 3: Find any FRAME whose parentId references the page, root, or "currentPage"
  for (const [nid, n] of Object.entries(sg.nodes)) {
    if (n.type === 'FRAME' && nid !== sg.rootId) {
      if (n.parentId === pageId || n.parentId === sg.rootId || n.parentId === 'currentPage') return nid
    }
  }

  return null
})

// SceneGraph is considered "real" (not just empty scaffold) when it has content beyond root+page
const hasRealSceneGraph = computed(() => {
  const sg = sceneGraphData.value
  if (!sg?.nodes) return false
  return Object.keys(sg.nodes).length > 2 // more than just root FRAME + CANVAS page
})

const showFullPageEditor = ref(false)

function openFullPageEditor() {
  showFullPageEditor.value = true
}

function closeFullPageEditor() {
  showFullPageEditor.value = false
}

async function onDesignSave(data) {
  const n = node.value
  if (!n) return
  try {
    // ── Diagnostic + roundtrip merge ─────────────────────────────────────
    // Editor's serialize is lossy in some cases (DOCUMENT root collapsed
    // to FRAME, leaf nodes dropped). Detect & merge to preserve rich data
    // while still landing the user's edits.
    const Counter = (nodes) => {
      const c = {}
      for (const nd of Object.values(nodes || {})) c[nd?.type] = (c[nd?.type] || 0) + 1
      return c
    }
    const existing = (() => {
      try { return JSON.parse(n.data?.sceneGraph || '{"nodes":{}}') } catch { return { nodes: {} } }
    })()
    const existingNodes = existing.nodes || {}
    const newNodes = data?.nodes || {}
    const existingTypes = Counter(existingNodes)
    const newTypes = Counter(newNodes)
    console.info('[InspectorPanel] onDesignSave',
      '\n  existing:', existingTypes, `total=${Object.keys(existingNodes).length}`,
      '\n  editor :', newTypes, `total=${Object.keys(newNodes).length}`,
      '\n  rootId existing=', existing.rootId, 'editor=', data?.rootId,
    )
    const LEAF_TYPES = ['TEXT', 'RECTANGLE', 'VECTOR', 'INSTANCE', 'ELLIPSE', 'LINE', 'POLYGON', 'STAR']
    const existingHas = (t) => existingTypes[t] > 0
    const newHas = (t) => newTypes[t] > 0
    const lostTypes = LEAF_TYPES.filter(t => existingHas(t) && !newHas(t))

    // ── Guard: never overwrite real content with a leaf-less graph ──────────
    // The editor can momentarily serialize to a bare frame skeleton (DOCUMENT
    // collapsed to FRAME, all leaf nodes dropped) during a store rebuild or a
    // tab-switch remount race. The merge above rescues this ONLY when `existing`
    // is readable — but if n.data.sceneGraph is transiently empty mid-churn,
    // `existing` reads as {} and the merge no-ops, so an empty UI gets persisted
    // over rich content. That is how "자동납부 신청 상세" lost its 21 text nodes
    // and showed empty after reload. Refuse the save unless we can positively
    // confirm the existing graph was already leaf-less (a genuinely empty UI).
    const leafCount = (types) => LEAF_TYPES.reduce((sum, t) => sum + (types[t] || 0), 0)
    const newLeafCount = leafCount(newTypes)
    const existingReadable = typeof n.data?.sceneGraph === 'string' && n.data.sceneGraph.trim().length > 0
    const existingLeafCount = leafCount(existingTypes)
    if (newLeafCount === 0 && !(existingReadable && existingLeafCount === 0)) {
      console.warn('[InspectorPanel] onDesignSave ABORTED — editor produced 0 leaf nodes ' +
        `(existingReadable=${existingReadable}, existingLeaf=${existingLeafCount}). ` +
        'Refusing to overwrite, would wipe content.')
      figmaPushStatus.value = 'error'
      figmaPushMessage.value = '저장 취소: 에디터가 빈 화면을 반환했습니다 (콘텐츠 보호). Design 탭을 다시 열고 시도하세요.'
      setTimeout(() => { figmaPushStatus.value = null }, 6000)
      return
    }

    let outGraph = data
    if (lostTypes.length > 0) {
      // Merge: editor's output is the authoritative version for ids it has
      // (user's position/fill/text edits land), but ids the editor dropped
      // are pulled from existing so the panel doesn't lose visible content.
      const mergedNodes = { ...existingNodes }
      for (const [id, nd] of Object.entries(newNodes)) {
        mergedNodes[id] = nd  // editor's value wins for every id editor knows
      }
      outGraph = {
        ...existing,
        ...data,
        nodes: mergedNodes,
        rootId: existing.rootId || data.rootId,
      }
      console.warn('[InspectorPanel] editor dropped types: %s — merged %d existing + %d editor → %d nodes',
        lostTypes.join(', '),
        Object.keys(existingNodes).length,
        Object.keys(newNodes).length,
        Object.keys(mergedNodes).length,
      )
    } else {
      console.info('[InspectorPanel] editor preserved leaf types → using editor output as-is')
    }

    const sceneGraphStr = JSON.stringify(outGraph)
    await fetch(`/api/graph/update-node/${n.id}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ sceneGraph: sceneGraphStr })
    })
    // Propagate to local state so Preview tab / tab-switch reflects the saved
    // scene graph. Updating node.data.sceneGraph changes `sceneGraphData`,
    // which re-triggers FrameEditor's watch(sceneData) → it swaps in a fresh
    // store. FrameEditor now provides that store through a stable proxy
    // (provideEditor(editorProxy)), so child inject() consumers follow the new
    // store in place — no full remount/flash needed. (We used to bump
    // designEditorKey here to force unmount+remount; removed now that the
    // editor refreshes reactively.)
    if (n.data) {
      n.data = { ...n.data, sceneGraph: sceneGraphStr }
    }
    const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
    if (storeNode?.data) {
      storeNode.data = { ...storeNode.data, sceneGraph: sceneGraphStr }
    }
    emit('updated')

    // Push to Figma via the 016 binding path. Backend reads the just-persisted
    // sceneGraph from Neo4j and queues UPDATE_FRAME_FROM_SCENE_GRAPH for the
    // plugin — no API token, no SYNC_FRAME handshake. We always attempt the
    // call here and let the backend decide: it returns ok=false with an errorKo
    // when figmaNodeId is missing or binding is inactive. The frontend's
    // n.data.figmaNodeId is sometimes stale (canvas store cached pre-sync),
    // so a client-side gate would skip valid pushes.
    // Figma 가 꺼진 서버(고객 서버)는 저장만 — Figma 경로는 404 로 막혀 있다
    if (FIGMA_OFF.value) {
      figmaPushStatus.value = 'saved'
      figmaPushMessage.value = '저장했습니다.'
      setTimeout(() => { figmaPushStatus.value = null }, 3000)
      return
    }
    figmaPushStatus.value = 'pushing'
    figmaPushMessage.value = 'Figma 동기화 중...'
    try {
      const resp = await fetch(`/api/figma-binding/update-frame/${encodeURIComponent(n.id)}`, {
        method: 'POST',
      })
      const body = await resp.json().catch(() => ({}))
      if (!resp.ok || body?.ok === false) {
        // 200 with ok=false carries errorKo. Other statuses use detail.
        throw new Error(body?.errorKo || body?.detail || `Figma 동기화 실패 (${resp.status})`)
      }
      figmaPushStatus.value = 'success'
      figmaPushMessage.value = `Figma 동기화 완료 (${body?.nodesCreated ?? '?'}개 노드)`
      setTimeout(() => { figmaPushStatus.value = null }, 3000)
    } catch (pushErr) {
      figmaPushStatus.value = 'error'
      figmaPushMessage.value = 'Figma 동기화 실패: ' + (pushErr?.message || pushErr)
      setTimeout(() => { figmaPushStatus.value = null }, 6000)
    }
  } catch (e) {
    figmaPushStatus.value = 'error'
    figmaPushMessage.value = '저장 실패: ' + (e?.message || e)
    setTimeout(() => { figmaPushStatus.value = null }, 6000)
    console.error('[InspectorPanel] Failed to save design:', e)
  }
}

const figmaPushStatus = ref(null) // null | 'pushing' | 'success' | 'error' | 'saved'
const figmaPushMessage = ref('')

/**
 * Push SceneGraph to Figma Plugin via SYNC_FRAME command.
 * Extracts all TEXT nodes with their content, fontSize, and name.
 * For new frames: Plugin creates TEXT nodes.
 * For existing frames: Plugin updates matching TEXT nodes by name.
 */
async function pushToFigmaPlugin(fileKey, figmaNodeId, frameName, sceneGraphData) {
  if (!sceneGraphData?.nodes) return

  figmaPushStatus.value = 'pushing'
  figmaPushMessage.value = 'Figma 동기화 중...'

  // Extract TEXT node info (name + text + fontSize for creation)
  const textUpdates = []
  for (const [nid, sn] of Object.entries(sceneGraphData.nodes)) {
    if (sn.type !== 'TEXT' || !sn.text) continue
    textUpdates.push({
      nodeId: sn.componentId || nid.replace('_', ':'),
      text: sn.text,
      name: sn.name || '',
      fontSize: sn.fontSize || 14,
    })
  }

  try {
    const resp = await fetch('/api/figma-plugin/update-nodes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        file_key: fileKey,
        node_updates: [{
          nodeId: '__SYNC_FRAME__',
          props: {
            __syncFrame: true,
            figmaNodeId: figmaNodeId || null,
            frameName: frameName || 'Wireframe',
            textUpdates,
            sceneGraph: sceneGraphData,
            uiNodeId: node.value?.id,
          }
        }]
      })
    })

    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}))
      throw new Error(data.detail || `Push 실패 (${resp.status})`)
    }

    const result = await resp.json()
    figmaPushStatus.value = 'success'
    figmaPushMessage.value = 'Figma에 전송됨, Plugin 처리 대기...'

    // Poll for Plugin's result (handshake)
    pollForPluginResult(fileKey, frameName)
      .then((syncResult) => {
        if (syncResult) {
          figmaPushMessage.value = syncResult.message || `Figma 동기화 완료 (ID: ${syncResult.frameId})`
          // Save the figmaNodeId from plugin result
          if (syncResult.frameId && node.value) {
            const n = node.value
            if (n.data) n.data = { ...n.data, figmaNodeId: syncResult.frameId, figmaFileKey: fileKey }
            const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
            if (storeNode?.data) storeNode.data = { ...storeNode.data, figmaNodeId: syncResult.frameId, figmaFileKey: fileKey }
            // Persist to Neo4j
            fetch(`/api/graph/update-node/${n.id}`, {
              method: 'PUT',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ figmaNodeId: syncResult.frameId, figmaFileKey: fileKey })
            }).catch(() => {})
          }
          setTimeout(() => { figmaPushStatus.value = null }, 4000)
        }
      })
      .catch(() => {
        setTimeout(() => { figmaPushStatus.value = null }, 5000)
      })
  } catch (e) {
    figmaPushStatus.value = 'error'
    figmaPushMessage.value = e?.message || 'Figma 동기화 실패'
    setTimeout(() => { figmaPushStatus.value = null }, 6000)
    console.warn('[FigmaSync]', e)
  }
}

async function onFullPageSave(data) {
  await onDesignSave(data)
  showFullPageEditor.value = false
}

// Traceability state
const traceData = ref(null)
const traceLoading = ref(false)
const traceError = ref(null)
const expandedBLs = ref(new Set())

// Single sources list — no grounded/ungrounded split. Each US is shown the
// same; expanding reveals BL+function detail if present, or a "매핑된 BL 없음"
// note if not (verification §3.8: ungrounded US's source-of-truth ends at BPM
// Task description, with no Analyzer Rule chain to surface).
const allSources = computed(() => traceData.value?.sources || [])
// Count for caption — how many of the listed US's actually carry BL grounding.
const groundedCount = computed(() =>
  allSources.value.filter(s => (s.rules || []).length > 0).length
)

// Per-node-type primary-source emphasis (verification §3.8 + node intent):
//   Aggregate → Root Table(s): the DB table this Aggregate is grounded in.
//                Extracted from WRITES tables across all source functions.
//   Command   → Input contract GWT: the converted Rule given/when as the
//                command's input contract (then is emit territory).
//   Event     → Acceptance test GWT: full given/when/then + writes as the
//                event's output contract.
const nodeType = computed(() => traceData.value?.node?.type || '')

// Returns [{ name, ops, columns, sources }] — Aggregate's grounding tables.
//
// Signal priority:
//   1. Rule.WRITES operations (operation-level Rule grounding)
//   2. FUNCTION.WRITES (next — function-level write target)
//   3. FUNCTION.READS (fallback — at least the source schema this Aggregate sees)
//
// Most ingestion runs land in tier 1 or 2; tier 3 covers read-mostly grounded
// US's (validation/lookup functions) where the Aggregate's table grounding
// only shows up as schema-read, not write.
const primaryRootTables = computed(() => {
  if (nodeType.value !== 'Aggregate') return []
  const tableMap = new Map() // tname -> { name, ops: Set, columns, sources: Set, tier }
  // ⚠ `via` 도 끌고 간다 (2026-10-21 · ISS-61). 호출 한 다리 건너 닿는 테이블이
  // 여기로 들어오기 시작했는데, 직접인지 아닌지를 안 들고 오면 Aggregate 근거가
  // **직접 친 것처럼** 보인다. 한 테이블에 직접이 하나라도 있으면 직접이 이긴다.
  const upsert = (tname, op, columns, usid, tier, via) => {
    if (!tableMap.has(tname)) {
      tableMap.set(tname, {
        name: tname,
        ops: new Set(),
        // ⚠ `via` 는 **접근 종류마다** 다르다 (2026-10-22). 표 하나에 하나만
        //   들고 있으면 `READS 직접 + WRITES 경유` 인 표가 통째로 "직접" 이
        //   되어, **경유인 쓰기가 직접인 척**한다. 실측에서 걸렸다.
        opVia: new Map(),
        columns: columns || [],
        sources: new Set(),
        tier,
      })
    }
    const entry = tableMap.get(tname)
    if (op) {
      entry.ops.add(op)
      // 같은 표·같은 접근에 직접이 이미 있으면 **직접이 이긴다**.
      if (entry.opVia.get(op) !== 'direct') entry.opVia.set(op, via || 'direct')
    }
    if (usid) entry.sources.add(usid)
    if (tier < entry.tier) entry.tier = tier
    if ((!entry.columns || !entry.columns.length) && columns?.length) {
      entry.columns = columns
    }
  }
  const groundedOnly = allSources.value.filter(s => (s.rules || []).length > 0)

  // Tier 1: direct Rule.WRITES operations
  for (const src of groundedOnly) {
    const usid = src.us?.id || ''
    for (const rule of (src.rules || [])) {
      for (const w of (rule.writes || [])) {
        if (!w.table) continue
        const access = (w.access || '').toUpperCase()
        const op = (w.op || '').toUpperCase()
        // Read-only facts do not ground an Aggregate root.
        if (access === 'READ' || (!access && op === 'READ')) continue
        const displayOp = op && op !== 'UNKNOWN'
          ? op
          : (access === 'READ_WRITE' ? 'READ_WRITE' : 'WRITES')
        upsert(w.table, displayOp, null, usid, 1, 'direct')
      }
    }
  }
  // Tier 2 + 3: FUNCTION.WRITES / READS fallback
  for (const src of groundedOnly) {
    const usid = src.us?.id || ''
    for (const fn of (src.functions || [])) {
      for (const tbl of (fn.tables || [])) {
        if (!tbl.name) continue
        // 백엔드가 **접근 종류마다** `via` 를 실어 보낸다 (2026-10-22).
        for (const a of (tbl.accesses || [])) {
          if (!a?.op) continue
          upsert(tbl.name, a.op, tbl.columns, usid, a.op === 'WRITES' ? 2 : 3,
                 a.via || 'direct')
        }
      }
    }
  }

  return [...tableMap.values()]
    .map(t => ({
      ...t,
      // 화면은 `[{op, via}]` 로 받는다 — 배지를 접근마다 따로 붙이기 위해서다.
      accesses: [...t.ops].sort().map(op => ({ op, via: t.opVia.get(op) || 'direct' })),
      ops: [...t.ops].sort(),
      sources: [...t.sources],
    }))
    .sort((a, b) => a.tier - b.tier)
})

// Returns [{ given, when, then, fromUs, ruleSeq, ruleTitle }] — picks the
// canonical Example GWT per US (first rule with given/when/then content).
const primaryAcceptanceTests = computed(() => {
  if (nodeType.value !== 'Command' && nodeType.value !== 'Event') return []
  const out = []
  for (const src of allSources.value) {
    const ruleWithGwt = (src.rules || []).find(r => r.given || r.when || r.then)
    if (!ruleWithGwt) continue
    out.push({
      usId: src.us?.id || '',
      ruleSeq: ruleWithGwt.seq || '',
      ruleTitle: ruleWithGwt.title || '',
      given: ruleWithGwt.given || '',
      when: ruleWithGwt.when || '',
      then: ruleWithGwt.then || '',
    })
  }
  return out
})

function toggleBL(seq) {
  if (expandedBLs.value.has(seq)) {
    expandedBLs.value.delete(seq)
  } else {
    expandedBLs.value.add(seq)
  }
  expandedBLs.value = new Set(expandedBLs.value) // trigger reactivity
}

async function loadTraceability(nodeId) {
  traceLoading.value = true
  traceError.value = null
  traceData.value = null
  expandedBLs.value = new Set()
  try {
    const res = await fetch(`/api/graph/traceability/${encodeURIComponent(nodeId)}`)
    if (!res.ok) {
      traceError.value = res.status === 404 ? '출처 정보가 없습니다' : '조회 실패'
      return
    }
    traceData.value = await res.json()
  } catch (e) {
    traceError.value = '서버 연결 실패'
  } finally {
    traceLoading.value = false
  }
}

const activeTab = ref(normalizeInspectorTab(props.initialTab, nodeLabel.value))
// EM1 — ReadModel CQRS 모달 (탭 바 우측 ⚡ CQRS 버튼에서 열림).
const showCqrsModal = ref(false)
// Monotonic counter to force FrameEditor re-creation when Design tab is re-opened
// (CanvasKit WebGL resources are destroyed on unmount and cannot be reused)
const designEditorKey = ref(0)
watch(activeTab, (tab) => {
  if (tab === 'design') designEditorKey.value++
})

// FrameEditor visibility flag — kept as a stable `true` for now. The previous
// two-phase remount (false → nextTick → true) actually amplified the vnode
// errors by causing Suspense + async-component to interleave teardowns. The
// real fix lives in open-pencil's FrameEditor.vue where pending async work
// (setTimeout, ResizeObserver, font preload Promise) now bails out on
// onBeforeUnmount via an `unmounted` guard.
const frameEditorVisible = ref(true)
watch(
  () => props.initialTab,
  v => {
    if (v) activeTab.value = normalizeInspectorTab(v, nodeLabel.value)
  }
)

// Node label resolves asynchronously after a node switch, so the initialTab
// watcher above can run with a stale label and fall back to 'properties' even
// when 'preview' was requested for a UI node. Re-apply the requested tab once
// the label is known. (Fires only when the label actually changes — a user's
// manual tab switch on the same node is preserved.)
watch(nodeLabel, (label) => {
  if (props.initialTab) activeTab.value = normalizeInspectorTab(props.initialTab, label)
})

watch(activeTab, (tab) => {
  if (tab === 'traceability' && props.nodeId && !traceData.value) {
    loadTraceability(props.nodeId)
  }
  // NOTE: Auto-generation removed — users should click the component button
  // or explicitly start conversion from the Design tab's empty state UI.
})

watch(() => props.nodeId, () => {
  traceData.value = null
  traceError.value = null
})

const saving = ref(false)
const error = ref(null)
const successMsg = ref(null)

const propertyEditorRef = ref(null)
const propIsDirty = ref(false)
const propHasBlockingErrors = ref(false)

const showPropertyEditor = computed(() => {
  return ['Aggregate', 'Command', 'Event', 'ReadModel'].includes(nodeLabel.value)
})

const showGWTEditor = computed(() => {
  // Policy GWT generation is disabled - only show GWT editor for Commands
  return nodeLabel.value === 'Command'
})

// Aggregate-only "View Detail" affordance — drills into the Aggregate tab.
const isAggregateNode = computed(() => nodeLabel.value === 'Aggregate')

function openAggregateDetail() {
  const n = node.value
  if (!n) return
  const aggregateId = n.id || n.data?.id
  if (!aggregateId) return
  // bcId from the canvas node's parent BC, else the fetched bcId; otherwise
  // null — the store resolves it via expand-with-bc.
  const bcId = n.parentNode || n.data?.bcId || null

  // 043-fix — Proposal 미리보기 중(예: Command/Event/ReadModel '열기'로 진입한 Design 캔버스)
  // 에는 그냥 Data 탭으로 전환 + focusAggregate 하면 안 된다. 미리보기 세션 viewer 가 'design'
  // 이라 Data 뷰어 fetch 가 미리보기가 아닌 라이브 엔드포인트로 빠지고, 신규(CREATE) Aggregate
  // 는 라이브 그래프에 아직 없어 'Failed to fetch aggregates: Not Found'(404)가 난다.
  // → Aggregate tactical '열기'와 동일하게 Data 뷰어 *미리보기* 로 다시 연다(앱 셸이
  //    robo:open-preview 를 수신해 탭 전환 + preview 진입 + 포커스 오케스트레이션).
  //    캔버스 노드는 build_design_preview 가 부여한 bcId 를 들고 있고, Data 오버레이는
  //    동일한 temp id(PREVIEW:<pid>:<idx>)를 쓰므로 (aggregateId, bcId)로 정확히 포커스된다.
  const ps = usePreviewSession()
  if (ps.active && ps.proposalId) {
    // 이 Design 인스펙터를 먼저 닫는다(panelMode='none'). 아래 endPreview 가 미리보기 전용
    // 노드(예: AGG-cart)를 캔버스에서 걷어내면, 이 인스펙터가 KeepAlive 로 남아 그 노드를
    // expand-with-bc 로 재요청(404)하게 되므로 미리 언마운트한다.
    emit('close')
    // 떠나는 Design 캔버스 미리보기는 라이브 스냅샷으로 복원(잔존물 0).
    if (ps.viewer === 'design') canvasStore.endPreview()
    window.dispatchEvent(new CustomEvent('robo:open-preview', {
      detail: {
        proposalId: ps.proposalId,
        viewer: 'data',
        targetNodeId: aggregateId,
        aggregateId,
        bcId,
        nodeLabel: 'Aggregate',
        label: ps.proposalId,
        title: n.data?.displayName || n.data?.name || n.data?.label || '',
        // 포커스 후 Data 뷰어 Inspector 를 자동으로 연다(AC 8).
        openInspector: true,
      },
    }))
    return
  }

  aggregateViewerStore.focusAggregate(aggregateId, bcId)
  if (appActiveTab) appActiveTab.value = 'Aggregate'
}

// UserStory branch (spec 019-userstory-properties-panel) — replaces the
// legacy UserStoryEditModal. Editor lives inside the properties tab and
// PATCHes /api/user-story/{id} on save.
const showUserStoryEditor = computed(() => nodeLabel.value === 'UserStory')

// Invariant branch (027 — aggregate-invariants). Invariant property editing
// lives in this right-side panel; the dedicated editor manages its own
// load/save against /api/invariants.
const showInvariantEditor = computed(() => nodeLabel.value === 'Invariant')

// 029 — ImplementationFile branch. Tabs/forms are hidden; the body is just
// the source viewer + a back link to the parent design element.
const isImplementationFile = computed(() => nodeLabel.value === 'ImplementationFile')
const implementationFilePath = computed(() => {
  if (!isImplementationFile.value) return null
  const n = node.value
  return n?.data?.path || n?.data?.file_path || null
})
const implementationFileParent = computed(() => {
  if (!isImplementationFile.value) return null
  const n = node.value
  return {
    id: n?.data?.elementId || null,
    kind: n?.data?.elementKind || null,
    name: n?.data?.elementName || null,
    role: n?.data?.role || 'primary',
  }
})

const USER_STORY_PRIORITY_OPTIONS = ['low', 'medium', 'high']
const USER_STORY_STATUS_OPTIONS = ['draft', 'new', 'in-progress', 'approved', 'implemented', 'done']
const MAX_ACCEPTANCE_CRITERIA = 100

const userStoryForm = ref({
  role: '',
  action: '',
  benefit: '',
  priority: 'medium',
  status: 'draft',
  acceptanceCriteria: [],
  criteriaUserEdited: false,
  criteriaEditedAt: null
})
const userStoryInitial = ref(null)
const userStorySaving = ref(false)
const userStoryError = ref(null)
const userStorySuccess = ref(null)

function resetUserStoryFormFromNode() {
  const n = node.value
  if (!n) {
    userStoryInitial.value = null
    return
  }
  const d = n.data || {}
  const snap = {
    role: d.role || '',
    action: d.action || '',
    benefit: d.benefit || '',
    priority: d.priority || 'medium',
    status: d.status || 'draft',
    acceptanceCriteria: Array.isArray(d.acceptanceCriteria) ? [...d.acceptanceCriteria] : [],
    criteriaUserEdited: !!d.criteriaUserEdited,
    criteriaEditedAt: d.criteriaEditedAt || null
  }
  userStoryForm.value = { ...snap }
  userStoryInitial.value = { ...snap, acceptanceCriteria: [...snap.acceptanceCriteria] }
  userStoryError.value = null
  userStorySuccess.value = null
}

const userStoryDirty = computed(() => {
  if (!userStoryInitial.value) return false
  const cur = userStoryForm.value
  const orig = userStoryInitial.value
  if (cur.role !== orig.role) return true
  if (cur.action !== orig.action) return true
  if (cur.benefit !== orig.benefit) return true
  if (cur.priority !== orig.priority) return true
  if (cur.status !== orig.status) return true
  if (cur.acceptanceCriteria.length !== orig.acceptanceCriteria.length) return true
  for (let i = 0; i < cur.acceptanceCriteria.length; i++) {
    if (cur.acceptanceCriteria[i] !== orig.acceptanceCriteria[i]) return true
  }
  return false
})

const userStoryCriteriaDirty = computed(() => {
  if (!userStoryInitial.value) return false
  const cur = userStoryForm.value.acceptanceCriteria
  const orig = userStoryInitial.value.acceptanceCriteria
  if (cur.length !== orig.length) return true
  for (let i = 0; i < cur.length; i++) {
    if (cur[i] !== orig[i]) return true
  }
  return false
})

function addAcceptanceCriterion() {
  if (userStoryForm.value.acceptanceCriteria.length >= MAX_ACCEPTANCE_CRITERIA) {
    userStoryError.value = `Acceptance Criteria 최대 ${MAX_ACCEPTANCE_CRITERIA}개까지 추가 가능합니다.`
    return
  }
  userStoryForm.value.acceptanceCriteria.push('')
}

function removeAcceptanceCriterion(idx) {
  if (idx < 0 || idx >= userStoryForm.value.acceptanceCriteria.length) return
  userStoryForm.value.acceptanceCriteria.splice(idx, 1)
}

function moveCriterionUp(idx) {
  if (idx <= 0 || idx >= userStoryForm.value.acceptanceCriteria.length) return
  const arr = userStoryForm.value.acceptanceCriteria
  ;[arr[idx - 1], arr[idx]] = [arr[idx], arr[idx - 1]]
}

function moveCriterionDown(idx) {
  const arr = userStoryForm.value.acceptanceCriteria
  if (idx < 0 || idx >= arr.length - 1) return
  ;[arr[idx], arr[idx + 1]] = [arr[idx + 1], arr[idx]]
}

async function saveUserStory() {
  if (!node.value) return
  if (!userStoryDirty.value) return
  const id = node.value.id
  const opId = newOpId('us_save')

  // Build delta-PATCH body — only include changed fields.
  const cur = userStoryForm.value
  const orig = userStoryInitial.value || {}
  const body = {}
  if (cur.role !== orig.role) body.role = cur.role
  if (cur.action !== orig.action) body.action = cur.action
  if (cur.benefit !== orig.benefit) body.benefit = cur.benefit
  if (cur.priority !== orig.priority) body.priority = cur.priority
  if (cur.status !== orig.status) body.status = cur.status
  if (userStoryCriteriaDirty.value) {
    // Strip empty-after-trim entries (server does the same but UX consistency
    // matters: the user sees the same list they will get back).
    body.acceptance_criteria = cur.acceptanceCriteria
      .map(s => (typeof s === 'string' ? s.trim() : ''))
      .filter(s => s.length > 0)
  }

  if (Object.keys(body).length === 0) return

  userStorySaving.value = true
  userStoryError.value = null
  userStorySuccess.value = null
  try {
    const res = await fetch(`/api/user-story/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
    if (!res.ok) {
      let msg = `HTTP ${res.status}`
      try {
        const detail = await res.json()
        if (detail && detail.detail) msg = detail.detail
      } catch (_) { /* keep msg */ }
      throw new Error(msg)
    }
    const updated = await res.json()
    log.info('user_story_patch_done', 'UserStory PATCH succeeded.', {
      opId,
      nodeId: id,
      changedFields: Object.keys(body),
      criteriaUserEdited: !!updated.criteriaUserEdited
    })

    // Update local form state from the server response so subsequent dirty
    // checks compare against the new persisted state.
    if (node.value && node.value.data) {
      Object.assign(node.value.data, {
        role: updated.role,
        action: updated.action,
        benefit: updated.benefit,
        priority: updated.priority,
        status: updated.status,
        acceptanceCriteria: updated.acceptanceCriteria || [],
        criteriaUserEdited: !!updated.criteriaUserEdited,
        criteriaEditedAt: updated.criteriaEditedAt || null
      })
    }
    resetUserStoryFormFromNode()
    userStorySuccess.value = '저장되었습니다.'

    // Refresh the navigator so updated criteria/fields surface there too.
    try {
      const { useNavigatorStore } = await import('@/features/navigator/navigator.store')
      const navigatorStore = useNavigatorStore()
      await navigatorStore.refreshAll?.({ trigger: 'InspectorPanel:userStorySaved', userStoryId: id, opId })
    } catch (e) {
      log.warn('user_story_navigator_refresh_failed', 'Navigator refresh after UserStory save failed (non-fatal).', {
        opId, nodeId: id, error: e?.message || String(e)
      })
    }
    emit('updated', { id })
  } catch (e) {
    log.error('user_story_patch_error', 'UserStory PATCH failed.', {
      opId, nodeId: id, error: e?.message || String(e)
    })
    userStoryError.value = e?.message || '저장에 실패했습니다.'
  } finally {
    userStorySaving.value = false
  }
}

function onPropertyEditorStateChange(s) {
  propIsDirty.value = !!s?.isDirty
  propHasBlockingErrors.value = !!s?.hasBlockingErrors
}

const form = ref({
  name: '',
  description: '',
  template: '',
  actor: '',
  category: '',
  version: '',
  rootEntity: '',
  provisioningType: 'CQRS',
  isMultipleResult: '',
  attachedToId: '',
  attachedToType: '',
  attachedToName: '',
  // GWT fields
  given: null,
  when: null,
  then: null
})

const initial = ref(null)

function templateSummary(v) {
  const s = typeof v === 'string' ? v : v == null ? '' : String(v)
  const len = s.length
  const head = s.slice(0, 200)
  const tail = len > 280 ? s.slice(-80) : ''
  return { len, head, tail }
}

function redactForLog(value, depth = 0) {
  if (depth > 3) return value
  if (Array.isArray(value)) return value.map(v => redactForLog(v, depth + 1))
  if (value && typeof value === 'object') {
    const out = {}
    for (const [k, v] of Object.entries(value)) {
      if (k === 'template') out[k] = templateSummary(v)
      else out[k] = redactForLog(v, depth + 1)
    }
    return out
  }
  return value
}

// 깊은 복제 — gwtSets/given/when/then 같은 중첩 구조를 node.data·form·initial 이 공유 참조로
// 두면, GWT 모달의 제자리 필드 수정이 initial 까지 함께 바꿔 dirtyFields 비교가 항상 같다고
// 판정한다(저장 버튼 비활성). 스냅샷/initial 을 독립 복제해 참조를 끊는다.
function deepClone(value) {
  if (value === null || value === undefined) return value
  try {
    return structuredClone(value)
  } catch {
    return JSON.parse(JSON.stringify(value))
  }
}

function snapshotFromNode(n) {
  const data = n?.data || {}
  return {
    name: data.name ?? '',
    displayName: data.displayName ?? '',
    description: data.description ?? '',
    template: data.template ?? '',
    actor: data.actor ?? '',
    category: data.category ?? '',
    version: data.version ?? '',
    rootEntity: data.rootEntity ?? '',
    provisioningType: data.provisioningType ?? 'CQRS',
    isMultipleResult: data.isMultipleResult ?? '',
    attachedToId: data.attachedToId ?? '',
    attachedToType: data.attachedToType ?? '',
    attachedToName: data.attachedToName ?? '',
    enumerations: data.enumerations ?? [],
    valueObjects: data.valueObjects ?? [],
    // GWT fields (backward compatibility: use first row if gwtSets exists)
    // deepClone 으로 node.data 와 참조를 끊어, 모달의 제자리 필드 수정이 캔버스 노드 원본을
    // 직접 건드리지 않고 form 에만 머물게 한다(저장 시 명시적으로 영속).
    gwtSets: deepClone(data.gwtSets) || (data.given || data.when || data.then ? [{
      given: data.given ? { ...data.given, fieldValues: data.given.fieldValues || {} } : null,
      when: data.when ? { ...data.when, fieldValues: data.when.fieldValues || {} } : null,
      then: data.then ? { ...data.then, fieldValues: data.then.fieldValues || {} } : null
    }] : []),
    // For backward compatibility
    given: data.given ? deepClone({ ...data.given, fieldValues: data.given.fieldValues || {} }) : null,
    when: data.when ? deepClone({ ...data.when, fieldValues: data.when.fieldValues || {} }) : null,
    then: data.then ? deepClone({ ...data.then, fieldValues: data.then.fieldValues || {} }) : null
  }
}

function resetToNode() {
  if (!node.value) {
    log.info('inspector_reset_empty', 'Reset inspector form (no node).', {
      opId: newOpId('reset'),
      nodeId: props.nodeId,
      initialTab: props.initialTab
    })
    initial.value = null
    form.value = {
      name: '',
      displayName: '',
      description: '',
      template: '',
      actor: '',
      category: '',
      version: '',
      rootEntity: '',
      provisioningType: 'CQRS',
      isMultipleResult: '',
      attachedToId: '',
      attachedToType: '',
      attachedToName: '',
      gwtSets: [],
      given: null,
      when: null,
      then: null
    }
    return
  }
  const opId = newOpId('reset')
  const snap = snapshotFromNode(node.value)
  log.info('inspector_reset', 'Reset inspector form from node snapshot.', {
    opId,
    nodeId: node.value.id,
    nodeLabel: nodeLabel.value,
    snapshot: redactForLog(snap),
    rawNode: redactForLog({ id: node.value.id, type: node.value.type, data: node.value.data })
  })
  console.info('[RAW][InspectorPanel][inspector_reset]', {
    opId,
    node: redactForLog({ id: node.value.id, type: node.value.type, data: node.value.data }),
    snapshot: redactForLog(snap)
  })
  form.value = { ...form.value, ...snap }
  initial.value = deepClone(snap)
  error.value = null
  successMsg.value = null

  // Keep Property editor snapshot in sync (node.id doesn't change on updates)
  nextTick(() => {
    if (showPropertyEditor.value) {
      propertyEditorRef.value?.resetFromNode?.(node.value)
    }
  })

  // UserStory editor uses its own form/snapshot (not the schema-driven one).
  if (showUserStoryEditor.value) {
    resetUserStoryFormFromNode()
  } else {
    userStoryInitial.value = null
  }
}

// Watch for selected nodes changes and reset index if needed
watch(
  () => selectedNodes.value.length,
  (newLength, oldLength) => {
    // Reset viewing index when selection changes
    if (newLength === 0) {
      viewingNodeIndex.value = 0
    } else if (viewingNodeIndex.value >= newLength) {
      viewingNodeIndex.value = newLength - 1
    }
  }
)

watch(
  () => [props.nodeId, props.nodeData, viewingNodeIndex.value, selectedNodes.value.length],
  () => {
    // Reset fetched node data when nodeId changes
    if (props.nodeId && fetchedNodeData.value?.id !== props.nodeId) {
      fetchedNodeData.value = null
    }
    // nodeId 가 바뀌면 새 id 를 (한 번) 다시 fetch 할 수 있도록 시도 마커를 리셋.
    if (fetchAttemptedNodeId.value !== props.nodeId) {
      fetchAttemptedNodeId.value = null
    }
    
    // Reset viewing index when nodeId or nodeData changes (not from selected nodes)
    if (props.nodeId || props.nodeData) {
      viewingNodeIndex.value = 0
    }
    
    const opId = newOpId('open')
    log.info('inspector_open', 'Inspector opened / nodeId or nodeData changed.', {
      opId,
      nodeId: props.nodeId,
      hasNodeData: !!props.nodeData,
      selectedNodesCount: selectedNodes.value.length,
      viewingNodeIndex: viewingNodeIndex.value,
      initialTab: props.initialTab,
      node: redactForLog(node.value)
    })
    console.info('[RAW][InspectorPanel][inspector_open]', {
      opId,
      nodeId: props.nodeId,
      hasNodeData: !!props.nodeData,
      selectedNodesCount: selectedNodes.value.length,
      viewingNodeIndex: viewingNodeIndex.value,
      initialTab: props.initialTab,
      node: redactForLog(node.value)
    })
    activeTab.value = normalizeInspectorTab(props.initialTab || 'properties', nodeLabel.value)
    resetToNode()
  },
  { immediate: true }
)

const dirtyFields = computed(() => {
  if (!initial.value) return []
  const keys = schema.value?.fields?.map(f => f.key) || []
  const dirty = keys.filter(k => String(form.value[k] ?? '') !== String(initial.value[k] ?? ''))
  
  // Check GWT fields
  if (showGWTEditor.value) {
    const gwtFields = ['given', 'when', 'then']
    gwtFields.forEach(field => {
      const current = form.value[field]
      const original = initial.value[field]
      if (JSON.stringify(current) !== JSON.stringify(original)) {
        dirty.push(field)
      }
    })
    // 043-fix — given/when/then(0행)만으로는 시나리오 추가/삭제(gwtSets 길이/내용 변화)를
    // 못 잡아 '저장'이 비활성화된다. 번들 전체를 비교해 새 GWT 시나리오 변경도 dirty 로 본다
    // (shouldSaveGWTBundle 과 동일 기준).
    if (JSON.stringify(form.value.gwtSets || []) !== JSON.stringify(initial.value.gwtSets || [])) {
      dirty.push('gwtSets')
    }
  }

  return dirty
})

const isDirty = computed(() => dirtyFields.value.length > 0)

// **열어 둔 채로 남이 고치면 그 값이 보여야 한다.**
//
// 이 패널의 값은 열 때 한 번 채워지고 끝이었다. 그래서 읽기로 보는 사람은 옆
// 사람이 저장해도 **옛 값을 계속 보면서** "실시간이 안 된다"고 하게 된다.
// 두 창을 띄운 검사(`collab-two-users.spec.ts`)로 재현했다.
//
// **다시 읽어야 할 곳이 둘이다.** 이걸 한쪽만 해서 두 번 헛짚었다.
//
//     캔버스에 있는 노드     저장소가 갱신되면 `node` 가 따라온다
//     트리에서 연 노드       `fetchNodeFromAPI` 로 **한 번만** 읽는다.
//                            `fetchAttemptedNodeId` 가 재요청을 막고 있어서
//                            저장소가 갱신돼도 영영 옛 값이다
//
// 그래서 알림이 오면 그 마커를 지워 **다시 읽게** 한 뒤 form 을 채운다.
//
// 언제 다시 채우는가 — **내가 칠 수 없거나, 안 쳤을 때만.**
//
//     읽기로 보는 중(`!lockEditable`)   덮어쓸 내 글자가 없다
//     잡았지만 안 고쳤다(`!isDirty`)     역시 잃을 것이 없다
//     잡고 고치는 중                     **안 건드린다** — 치던 글자가 사라진다
//                                        대신 `conflictOnOpenElement` 가 알린다
function refetchOpenNodeFromRemote() {
  if (!lockedElementId.value) return
  if (lockEditable.value && isDirty.value) return
  // 트리에서 연 노드를 다시 읽게 한다. 안 지우면 재요청 자체가 막혀 있다.
  if (props.nodeId) {
    fetchedNodeData.value = null
    fetchAttemptedNodeId.value = null
  }
  nextTick(() => resetToNode())
}

// 목록이 실린 알림(AI 채팅 등)과 목록 없는 보통의 쓰기(`PUT /api/graph/...`)를
// 둘 다 받는다. 목록 쪽만 들었다가 한 번 헛짚었다 — 보통의 저장은 목록을 안 싣는다.
useRemoteChanges((changes) => {
  const openId = lockedElementId.value
  if (!openId || !Array.isArray(changes)) return
  if (changes.some((c) => c && c.targetId === openId)) refetchOpenNodeFromRemote()
})
useDataRefresh(() => refetchOpenNodeFromRemote())

function generateChangeId(prefix = 'inspector') {
  return `${prefix}-${Date.now()}-${Math.random().toString(36).substr(2, 9)}`
}

async function safeJson(response) {
  try {
    return await response.json()
  } catch {
    return null
  }
}

// 043-fix — 미리보기(Design) 저장: draft[] + GWT 를 제안 diff 로 보내고, 응답으로 온
// 갱신된 Design 미리보기 그래프로 캔버스를 재렌더한 뒤 인스펙터 폼을 동기화한다.
async function savePreviewDesign(changes, shouldSaveGWTBundle, opId) {
  const ps = usePreviewSession()
  const body = {
    bcId: ps.bcId,
    drafts: changes,
    approvedChangeIds: changes.map(c => c.changeId),
  }
  if (shouldSaveGWTBundle) {
    body.gwt = { targetId: node.value.id, gwtSets: form.value.gwtSets || [] }
  }
  const resp = await fetch(`/api/proposals/${ps.proposalId}/preview/design/confirm`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  const tree = await safeJson(resp)
  if (!resp.ok) {
    throw new Error(tree?.detail || `API error: ${resp.status}`)
  }

  // 갱신된 미리보기 그래프로 캔버스 재렌더(라이브 스냅샷은 beginPreview 가 보존 중).
  const nodeId = node.value.id
  if (Array.isArray(tree?.nodes)) {
    canvasStore.clearCanvas()
    canvasStore.addNodesWithLayout(tree.nodes, tree.relationships || [], tree.bcContext || null)
    await nextTick()
    if (canvasStore.isOnCanvas(nodeId)) canvasStore.selectNode(nodeId)
  }

  // 인스펙터 폼/initial 을 재렌더된 노드 기준으로 동기화(영속된 값 + dirty 해제).
  const latest = canvasStore.nodes.find(n => n.id === nodeId) || null
  if (latest) {
    const snap = snapshotFromNode(latest)
    form.value = { ...form.value, ...snap }
    initial.value = deepClone(snap)
    nextTick(() => {
      if (showPropertyEditor.value) propertyEditorRef.value?.resetFromNode?.(latest)
    })
  } else {
    initial.value = deepClone(form.value)
  }

  // Proposals 탭(Impact Map·Diff)이 다시 클릭하지 않아도 최신화되도록 알린다.
  if (ps.proposalId) {
    window.dispatchEvent(new CustomEvent('robo:proposal-diff-changed', {
      detail: { proposalId: ps.proposalId },
    }))
  }

  const appliedCount = tree?._preview?.appliedCount
  successMsg.value = appliedCount === 0
    ? '반영할 대상을 찾지 못했습니다(변경 없음).'
    : '제안(Tactical Diff)에 반영되었습니다.'
  log.info('inspector_preview_save_done', 'Inspector preview(design) save completed.', {
    opId, nodeId, appliedCount,
  })
  emit('updated')
}

async function save() {
  if (!node.value || !initial.value) return
  if (!isDirty.value && !propIsDirty.value) return
  if (propHasBlockingErrors.value) {
    error.value = 'Property 입력 오류를 수정한 뒤 저장하세요.'
    return
  }

  const opId = newOpId('save')
  saving.value = true
  error.value = null
  successMsg.value = null

  try {
    const changes = []
    const shouldSaveGWTBundle = showGWTEditor.value && JSON.stringify(form.value.gwtSets || []) !== JSON.stringify(initial.value.gwtSets || [])

    // Property drafts (create/update/rename/delete)
    if (showPropertyEditor.value) {
      const propRes = propertyEditorRef.value?.buildDraftChanges?.() || { drafts: [], errors: [] }
      const propErrors = Array.isArray(propRes?.errors) ? propRes.errors : []
      if (propErrors.length) {
        throw new Error(propErrors.join('\n'))
      }
      const propDrafts = Array.isArray(propRes?.drafts) ? propRes.drafts : []
      propDrafts.forEach(d => changes.push(d))
    }

    // rename (name)
    if (String(form.value.name) !== String(initial.value.name)) {
      changes.push({
        changeId: generateChangeId('rename'),
        action: 'rename',
        targetId: node.value.id,
        targetName: String(form.value.name || ''),
        targetType: nodeLabel.value,
        updates: {}
      })
    }

    // update (other fields)
    const updates = {}
    for (const f of schema.value.fields) {
      if (f.key === 'name') continue
      const next = form.value[f.key]
      const prev = initial.value[f.key]
      if (String(next ?? '') !== String(prev ?? '')) {
        updates[f.key] = next
      }
    }
    
    // NOTE: GWT is saved via /api/graph/gwt/upsert (single bundle node), not via /api/chat/confirm.
    
    if (Object.keys(updates).length) {
      changes.push({
        changeId: generateChangeId('update'),
        action: 'update',
        targetId: node.value.id,
        targetName: String(form.value.name || ''),
        targetType: nodeLabel.value,
        updates
      })
    }

    // 043-fix — Design 캔버스 미리보기 중에는 라이브 그래프(/api/chat/confirm·gwt/upsert)가
    // 아니라 Proposal.tacticalDiff 에 반영한다(라이브 무변경, Constitution I). 갱신된 Design
    // 미리보기 그래프를 받아 캔버스를 재렌더하고 인스펙터 폼을 동기화한다.
    if (isPreviewFor('design')) {
      await savePreviewDesign(changes, shouldSaveGWTBundle, opId)
      return
    }

    // Save GWT bundle first (so UI doesn't lose decision-table edits)
    if (shouldSaveGWTBundle) {
      const first = (form.value.gwtSets || [])[0] || {}
      const given = first?.given || null
      const when = first?.when || null
      const then = first?.then || null

      const payload = {
        parentType: nodeLabel.value,
        parentId: node.value.id,
        givenRef: given
          ? {
              referencedNodeId: given.referencedNodeId,
              referencedNodeType: given.referencedNodeType,
              name: given.name
            }
          : null,
        whenRef: when
          ? {
              referencedNodeId: when.referencedNodeId,
              referencedNodeType: when.referencedNodeType,
              name: when.name
            }
          : null,
        thenRef: then
          ? {
              referencedNodeId: then.referencedNodeId,
              referencedNodeType: then.referencedNodeType,
              name: then.name
            }
          : null,
        testCases: (form.value.gwtSets || []).map(row => ({
          scenarioDescription: getGWTDescription(row) || null,
          givenFieldValues: (row?.given?.fieldValues || {}),
          whenFieldValues: (row?.when?.fieldValues || {}),
          thenFieldValues: (row?.then?.fieldValues || {})
        }))
      }

      const gwtRes = await fetch('/api/graph/gwt/upsert', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      })
      const gwtData = await safeJson(gwtRes)
      if (!gwtRes.ok || !gwtData?.success) {
        throw new Error(gwtData?.detail || 'GWT 저장 실패')
      }
    }

    if (!changes.length) {
      // Only GWT was saved
      initial.value = deepClone(form.value)
      successMsg.value = '저장되었습니다.'
      emit('updated')
      return
    }

    const payload = {
      drafts: changes,
      approvedChangeIds: changes.map(c => c.changeId)
    }

    log.info('inspector_save_request', 'Submitting change-apply confirm payload from Inspector.', {
      opId,
      nodeId: node.value.id,
      nodeLabel: nodeLabel.value,
      dirtyFields: dirtyFields.value,
      initial: redactForLog(initial.value),
      form: redactForLog(form.value),
      changes: redactForLog(changes),
      payload: redactForLog(payload)
    })
    console.info('[RAW][InspectorPanel][inspector_save_request]', {
      opId,
      nodeId: node.value.id,
      changes: redactForLog(changes),
      payload: redactForLog(payload)
    })

    const response = await fetch('/api/chat/confirm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload)
    })

    const data = await safeJson(response)
    log.info('inspector_save_response', 'Received response from /api/chat/confirm.', {
      opId,
      http: { ok: response.ok, status: response.status, statusText: response.statusText },
      responseBody: redactForLog(data)
    })
    console.info('[RAW][InspectorPanel][inspector_save_response]', {
      opId,
      http: { ok: response.ok, status: response.status, statusText: response.statusText },
      responseBody: redactForLog(data)
    })
    if (!response.ok) {
      throw new Error(data?.detail || `API error: ${response.status}`)
    }
    if (!data?.success) {
      const reason = Array.isArray(data?.errors) && data.errors.length ? data.errors.join('\n') : '알 수 없는 오류'
      throw new Error(reason)
    }

    const applied = data?.appliedChanges || []
    if (applied.length) {
      log.info('inspector_save_sync_start', 'Applying appliedChanges to canvas store.', {
        opId,
        appliedChanges: redactForLog(applied)
      })
      console.info('[RAW][InspectorPanel][inspector_save_sync_start]', { opId, appliedChanges: redactForLog(applied) })
      canvasStore.syncAfterChanges(applied)
      log.info('inspector_save_sync_done', 'Canvas store synced after Inspector save.', {
        opId,
        nodeId: node.value.id,
        currentNode: canvasStore.nodes.find(n => n.id === node.value.id) || null
      })
      console.info('[RAW][InspectorPanel][inspector_save_sync_done]', {
        opId,
        nodeId: node.value.id,
        currentNode: canvasStore.nodes.find(n => n.id === node.value.id) || null
      })

      // resync form/initial from store snapshot (server may normalize template)
      const latest = canvasStore.nodes.find(n => n.id === node.value.id) || null
      if (latest) {
        const snap = snapshotFromNode(latest)
        form.value = { ...form.value, ...snap }
        initial.value = deepClone(snap)

        // resync properties editor to store snapshot (keeps order stable while editing; sorts only after save)
        nextTick(() => {
          if (showPropertyEditor.value) {
            propertyEditorRef.value?.resetFromNode?.(latest)
          }
        })
      } else {
        // fallback: do not lose user's edits
        initial.value = deepClone(form.value)
      }
    } else {
      // reset dirty state based on current form values (do not lose user's edits)
      initial.value = deepClone(form.value)
    }

    successMsg.value = '저장되었습니다.'
    log.info('inspector_save_done', 'Inspector save completed.', { opId, nodeId: node.value.id })
    console.info('[RAW][InspectorPanel][inspector_save_done]', { opId, nodeId: node.value.id })
    emit('updated')
  } catch (e) {
    log.error('inspector_save_error', 'Inspector save failed.', {
      opId,
      nodeId: node.value?.id,
      nodeLabel: nodeLabel.value,
      error: e?.message || String(e),
      form: redactForLog(form.value),
      initial: redactForLog(initial.value)
    })
    console.error('[RAW][InspectorPanel][inspector_save_error]', {
      opId,
      error: e,
      form: redactForLog(form.value),
      initial: redactForLog(initial.value)
    })
    error.value = e?.message || String(e)
  } finally {
    saving.value = false
  }
}

function requestChat() {
  if (!node.value) return
  emit('request-chat', node.value.id)
}

// Copy wireframe template code
const templateCopied = ref(false)
async function copyTemplateCode() {
  const code = node.value?.data?.template
  if (!code) return
  try {
    await navigator.clipboard.writeText(code)
    templateCopied.value = true
    setTimeout(() => { templateCopied.value = false }, 2000)
  } catch {
    // fallback
    const ta = document.createElement('textarea')
    ta.value = code
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
    templateCopied.value = true
    setTimeout(() => { templateCopied.value = false }, 2000)
  }
}

// ── Export to Figma ──
const figmaExporting = ref(false)
const figmaCopied = ref(false)
const figmaError = ref(null)
const showFigmaSchemaModal = ref(false)

// ── Copy sceneGraph to Figma clipboard ──
const figSceneCopying = ref(false)
const figSceneCopied = ref(false)
const figSceneError = ref(null)

async function copySceneGraphToFigma() {
  const n = node.value
  if (!n?.data?.sceneGraph) return

  figSceneCopying.value = true
  figSceneError.value = null
  try {
    const { deserializeSceneGraph } = await import('open-pencil-fed/bridge/serialize')
    const { buildFigmaClipboardHTML, prefetchFigmaSchema } = await import('@open-pencil/core')

    await prefetchFigmaSchema()

    const sgData = typeof n.data.sceneGraph === 'string'
      ? JSON.parse(n.data.sceneGraph)
      : n.data.sceneGraph
    const graph = deserializeSceneGraph(sgData)

    // Find the main wireframe frame
    const pages = graph.getPages()
    let frameNode = null
    for (const page of pages) {
      for (const childId of page.childIds) {
        const child = graph.getNode(childId)
        if (child?.type === 'FRAME') { frameNode = child; break }
      }
      if (frameNode) break
    }

    if (!frameNode) throw new Error('No wireframe frame found in sceneGraph')

    const clipboardHtml = await buildFigmaClipboardHTML([frameNode], graph)
    if (!clipboardHtml) throw new Error('Failed to build Figma clipboard data')

    const blob = new Blob([clipboardHtml], { type: 'text/html' })
    const textBlob = new Blob(['OpenPencil wireframe'], { type: 'text/plain' })
    await navigator.clipboard.write([new ClipboardItem({ 'text/html': blob, 'text/plain': textBlob })])

    figSceneCopied.value = true
    setTimeout(() => { figSceneCopied.value = false }, 3000)
  } catch (e) {
    figSceneError.value = e?.message || 'Failed to copy to Figma clipboard'
    console.error('[CopySceneToFigma]', e)
  } finally {
    figSceneCopying.value = false
  }
}

// ── Auto-sync removed ──
// The previous frame_name-keyed polling against /api/figma-plugin/get-result
// was a pre-016 path. It indiscriminately overwrote the FrameEditor's local
// sceneGraph with whatever the plugin's last result happened to be — which
// caused silent data loss: a poll could fire while the LLM-generated rich
// sceneGraph was loaded, replace it with an empty plugin export, and the
// next Save & Sync would persist that empty graph to Neo4j.
//
// Figma → RA pull is now exclusive to the explicit "Figma에서 가져오기"
// button (pullFromFigmaToDesign → /api/figma-binding/pull-frame/{ui_id}),
// which is keyed by ui_id and only runs on user request.
function startFigmaAutoSync() { /* no-op */ }
function stopFigmaAutoSync() { /* no-op */ }

const hasFigmaConnection = computed(() => {
  // The REST-API-token path is being retired in favour of the Figma plugin,
  // so we no longer treat localStorage credentials as a "connection". Pull
  // is only meaningful when the node already carries a figmaNodeId — and
  // even then it's wired to a button that's currently hidden (see template).
  return !!node.value?.data?.figmaNodeId
})

// ── Figma Sync (pull/push) ──
const figmaSyncPulling = ref(false)
const figmaSyncError = ref(null)

async function pullFromFigma() {
  const n = node.value
  if (!n?.data?.figmaNodeId || !n?.data?.figmaFileKey) return

  // Get Figma API token from localStorage
  let apiToken = ''
  try {
    const creds = JSON.parse(localStorage.getItem('figma_api_creds') || '{}')
    apiToken = creds.apiToken || ''
  } catch {}
  if (!apiToken) {
    figmaSyncError.value = 'Figma API 토큰이 없습니다. 인제스천 모달에서 먼저 연결하세요.'
    return
  }

  figmaSyncPulling.value = true
  figmaSyncError.value = null
  try {
    const resp = await fetch('/api/ingest/figma-sync/pull', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        api_token: apiToken,
        file_key: n.data.figmaFileKey,
        figma_node_id: n.data.figmaNodeId,
        ui_node_id: n.id,
      })
    })
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}))
      throw new Error(data.detail || `Pull 실패 (${resp.status})`)
    }
    const result = await resp.json()
    // Update local node data
    if (n.data && result.sceneGraph) {
      n.data = { ...n.data, sceneGraph: result.sceneGraph }
    }
    const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
    if (storeNode?.data && result.sceneGraph) {
      storeNode.data = { ...storeNode.data, sceneGraph: result.sceneGraph }
    }
    emit('updated')
  } catch (e) {
    figmaSyncError.value = e?.message || 'Pull 실패'
    console.error('[FigmaSync:Pull]', e)
  } finally {
    figmaSyncPulling.value = false
  }
}

/**
 * Poll backend for Plugin sync result (handshake).
 * Plugin reports SYNC_RESULT → ui.html → backend /api/figma-plugin/report-result
 * Frontend polls /api/figma-plugin/get-result
 */
async function pollForPluginResult(fileKey, frameName, maxWait = 15000) {
  const start = Date.now()
  while (Date.now() - start < maxWait) {
    await new Promise(r => setTimeout(r, 2000))
    try {
      const resp = await fetch(`/api/figma-plugin/get-result?file_key=${encodeURIComponent(fileKey)}&frame_name=${encodeURIComponent(frameName)}`)
      if (resp.ok) {
        const data = await resp.json()
        if (data.result) return data.result
      }
    } catch (_e) {}
  }
  return null
}

/**
 * Pull from Figma and reload the Design editor.
 * Called from the FrameEditor's pull button.
 *
 * When a 016-style document binding is active, route through the new
 * /api/figma-binding/pull-frame/{ui_id} endpoint — plugin sends the full
 * Figma node tree (rich serializer), backend converts directly to a
 * SceneGraph (no lossy component extraction). Otherwise fall back to the
 * legacy 009 component-extraction flow which is still useful for files
 * built from a Figma component library.
 */
/**
 * 저장된 sceneGraph 를 Figma 로 내보낸다 — 가져오기의 짝.
 *
 * 지금까지 내보내기는 Design 탭에서 **저장할 때 딸려 나가기만 했다**
 * (`onDesignSave` 안의 update-frame 호출). 가져오기만 버튼이 있어서
 * 한쪽만 되는 것처럼 보였다. 같은 엔드포인트를 눌러서 부를 수 있게 한다.
 *
 * 백엔드가 그래프에 저장된 sceneGraph 를 읽어 플러그인 큐에 넣으므로,
 * 여기서 따로 저장하지 않는다 — **마지막으로 저장된 상태가 나간다.**
 */
async function pushToFigmaFromInspector() {
  const n = node.value
  if (!n) return

  figmaPushStatus.value = 'pushing'
  figmaPushMessage.value = 'Figma로 내보내는 중...'
  try {
    const resp = await fetch(`/api/figma-binding/update-frame/${encodeURIComponent(n.id)}`, {
      method: 'POST',
    })
    const body = await resp.json().catch(() => ({}))
    if (!resp.ok || body?.ok === false) {
      throw new Error(body?.errorKo || body?.detail || `Figma 내보내기 실패 (${resp.status})`)
    }
    figmaPushStatus.value = 'success'
    figmaPushMessage.value = `Figma로 내보냄 (${body?.nodesCreated ?? '?'}개 노드)`
    setTimeout(() => { figmaPushStatus.value = null }, 3000)
  } catch (e) {
    figmaPushStatus.value = 'error'
    figmaPushMessage.value = 'Figma 내보내기 실패: ' + (e?.message || e)
    setTimeout(() => { figmaPushStatus.value = null }, 6000)
    console.error('[FigmaPush]', e)
  }
}

async function pullFromFigmaToDesign() {
  const n = node.value
  if (!n) return

  // Fetch the active document binding once — it's both the source of truth
  // for the plugin's file key and for 016 binding-path detection below.
  let binding = null
  try {
    const bindingResp = await fetch('/api/figma-binding')
    if (bindingResp.ok) binding = await bindingResp.json()
  } catch (_e) { /* fall through */ }

  // File key resolution: node data → localStorage (REST modal) → plugin binding.
  // Plugin connections post the file key straight to the backend binding, so
  // it lives there rather than in localStorage or the node's data.
  let fileKey = n.data?.figmaFileKey
  if (!fileKey) {
    try { fileKey = JSON.parse(localStorage.getItem('figma_api_creds') || '{}').fileKey } catch (_e) {}
  }
  if (!fileKey && binding?.status === 'active') {
    fileKey = binding.figmaFileKey
  }
  if (!fileKey) {
    figmaPushStatus.value = 'error'
    figmaPushMessage.value = 'Figma File Key가 없습니다'
    setTimeout(() => { figmaPushStatus.value = null }, 4000)
    return
  }

  figmaPushStatus.value = 'pushing'
  figmaPushMessage.value = 'Figma Plugin에서 가져오는 중...'

  const frameName = n.data?.displayName || n.data?.name || ''
  const figmaNodeId = n.data?.figmaNodeId || null

  // Detect 016 binding from the binding fetched above. Requires an active
  // binding plus a figmaNodeId on the node to route through the rich path.
  const useBindingPath = binding?.status === 'active' && !!figmaNodeId

  try {
    if (useBindingPath) {
      // 016 path — direct sceneGraph conversion via plugin EXPORT_FRAME_BY_ID.
      const before = typeof n.data?.sceneGraph === 'string'
        ? n.data.sceneGraph
        : JSON.stringify(n.data?.sceneGraph ?? null)
      const resp = await fetch(`/api/figma-binding/pull-frame/${encodeURIComponent(n.id)}`, {
        method: 'POST',
      })
      if (!resp.ok) {
        const data = await resp.json().catch(() => ({}))
        throw new Error(data.detail || `Pull 실패 (${resp.status})`)
      }
      const result = await resp.json()
      let changed = false
      if (result.sceneGraph) {
        // 가져온 것이 지금 것과 같은지 본다. 늘 "가져옴" 이라고만 하면
        // **정상적으로 같은 것**과 **아무 일도 안 일어난 것**을 구별할 수 없다.
        //
        // `before` 는 **요청을 보내기 전에** 떠 둔 값이다. 백엔드가 pull 하면서
        // 그래프에 바로 쓰기 때문에, 응답을 받은 뒤에 읽으면 이미 새 값이라
        // 무엇을 비교해도 "같다"가 나온다.
        const after = typeof result.sceneGraph === 'string'
          ? result.sceneGraph
          : JSON.stringify(result.sceneGraph)
        changed = before !== after

        if (changed) {
          // 저장은 백엔드가 pull 처리 안에서 이미 했다(`SET u.sceneGraph`).
          // 여기서는 화면 상태만 맞춘다.
          if (n.data) n.data = { ...n.data, sceneGraph: result.sceneGraph }
          const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
          if (storeNode?.data) storeNode.data = { ...storeNode.data, sceneGraph: result.sceneGraph }
          designEditorKey.value++
          emit('updated')
        }
      }
      figmaPushStatus.value = 'success'
      figmaPushMessage.value = changed
        ? `Figma에서 가져옴 (${result.nodeCount || 0}개 노드)`
        : `Figma와 이미 같습니다 (${result.nodeCount || 0}개 노드) — 바뀐 것이 없습니다`
      setTimeout(() => { figmaPushStatus.value = null }, 5000)
      return
    }

    // 009 legacy path — component-based extraction via plugin EXPORT_FRAME.
    const resp = await fetch('/api/figma-plugin/update-nodes', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        file_key: fileKey,
        node_updates: [{
          nodeId: '_EXPORT_',
          props: {
            __exportFrame: true,
            figmaNodeId: figmaNodeId,
            frameName: frameName,
            uiNodeId: n.id,
          }
        }]
      })
    })
    if (!resp.ok) throw new Error('Plugin 명령 전송 실패')

    const result = await pollForPluginResult(fileKey, frameName, 20000)
    if (!result) {
      throw new Error('Plugin 응답 타임아웃 — Plugin이 연결되어 있는지 확인하세요')
    }

    if (result.sceneGraph) {
      if (n.data) n.data = { ...n.data, sceneGraph: result.sceneGraph, figmaNodeId: result.frameId, figmaFileKey: fileKey }
      const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
      if (storeNode?.data) storeNode.data = { ...storeNode.data, sceneGraph: result.sceneGraph, figmaNodeId: result.frameId, figmaFileKey: fileKey }
    }

    designEditorKey.value++
    emit('updated')

    figmaPushStatus.value = 'success'
    figmaPushMessage.value = result.message || `Figma에서 가져옴`
    setTimeout(() => { figmaPushStatus.value = null }, 4000)
  } catch (e) {
    figmaPushStatus.value = 'error'
    figmaPushMessage.value = e?.message || 'Figma Pull 실패'
    setTimeout(() => { figmaPushStatus.value = null }, 6000)
    console.error('[FigmaPull]', e)
  }
}

// ── Export as .fig file ──
const figFileExporting = ref(false)
const figFileError = ref(null)

async function exportAsFigFile() {
  const n = node.value
  if (!n?.data?.sceneGraph) return

  figFileExporting.value = true
  figFileError.value = null
  try {
    const resp = await fetch(`/api/graph/export-fig/${n.id}`, { method: 'POST' })
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}))
      throw new Error(data.detail || `Export failed (${resp.status})`)
    }
    const blob = await resp.blob()
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    const disposition = resp.headers.get('Content-Disposition')
    let filename = `${n.data.displayName || n.data.name || 'wireframe'}.fig`
    if (disposition) {
      const match = disposition.match(/filename="?([^"]+)"?/)
      if (match) filename = decodeURIComponent(match[1])
    }
    a.href = url
    a.download = filename
    document.body.appendChild(a)
    a.click()
    URL.revokeObjectURL(url)
    a.remove()
  } catch (e) {
    figFileError.value = e?.message || 'Failed to export .fig file'
    console.error('[ExportFigFile]', e)
  } finally {
    figFileExporting.value = false
  }
}
const hasFigmaSchema = ref(!!getCachedSchema())

async function exportToFigma() {
  const html = node.value?.data?.template
  if (!html) return

  if (!getCachedSchema()) {
    showFigmaSchemaModal.value = true
    return
  }

  figmaError.value = null
  figmaExporting.value = true
  try {
    const elements = parseHtmlWireframe(html)
    if (elements.length === 0) {
      figmaError.value = 'No wireframe elements detected'
      return
    }
    const clipboardHtml = elementsToFigmaClipboard(elements)
    await copyFigmaToClipboard(clipboardHtml)
    figmaCopied.value = true
    setTimeout(() => { figmaCopied.value = false }, 3000)
  } catch (e) {
    figmaError.value = e?.message || 'Export failed'
    console.error('[ExportToFigma]', e)
  } finally {
    figmaExporting.value = false
  }
}

async function onFigmaSchemaPaste(event) {
  try {
    const html = event.clipboardData?.getData('text/html')
    if (!html) {
      figmaError.value = 'No Figma data found. Copy an element from Figma first.'
      return
    }
    const data = readClipboardHTML(html)
    cacheSchema(data.schema)
    hasFigmaSchema.value = true
    showFigmaSchemaModal.value = false
    figmaError.value = null
    // Auto-proceed with export after capturing schema
    await exportToFigma()
  } catch (e) {
    figmaError.value = 'Failed to capture Figma schema. Make sure you copied an element from Figma.'
    console.error('[FigmaSchema]', e)
  }
}

function closeFigmaSchemaModal() {
  showFigmaSchemaModal.value = false
}

// Wireframe from screenshot upload
const wireframeUploading = ref(false)
const wireframeUploadError = ref(null)
const wireframeFileInputRef = ref(null)

// Wireframe generation mode: 'html-classic' or 'open-pencil-ai'
const wireframeGenMode = ref(localStorage.getItem('wireframe_generation_mode') || 'html-classic')
const showAIChatPanel = ref(false)

function setWireframeGenMode(mode) {
  wireframeGenMode.value = mode
  localStorage.setItem('wireframe_generation_mode', mode)
}

const componentGenLoading = ref(false)
const componentGenError = ref(null)

async function generateComponentWireframe() {
  const n = node.value
  if (!n) return

  componentGenLoading.value = true
  componentGenError.value = null
  try {
    const resp = await fetch(`/api/graph/generate-component-wireframe/${n.id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        display_language: localStorage.getItem('app_display_language') || 'ko'
      })
    })
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}))
      throw new Error(data.detail || `Generation failed (${resp.status})`)
    }
    const result = await resp.json()
    // Update local node data
    if (n.data && result.sceneGraph) {
      n.data = { ...n.data, sceneGraph: result.sceneGraph }
    }
    const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
    if (storeNode?.data && result.sceneGraph) {
      storeNode.data = { ...storeNode.data, sceneGraph: result.sceneGraph }
    }
    emit('updated')
  } catch (e) {
    componentGenError.value = e?.message || 'Failed to generate wireframe'
    console.error('[ComponentWireframe]', e)
  } finally {
    componentGenLoading.value = false
  }
}

function generateWithAI() {
  if (wireframeGenMode.value === 'open-pencil-ai') {
    showAIChatPanel.value = true
  } else if (wireframeGenMode.value === 'component') {
    generateComponentWireframe()
  } else {
    requestChat()
  }
}

function onAIChatUpdate(data) {
  // Save the SceneGraph from AI generation
  onDesignSave(data)
  showAIChatPanel.value = false
}

// ── Convert HTML wireframe to Figma-style design via open-pencil AI ──
const convertingToDesign = ref(false)
const convertPrompt = ref('')
const convertFailed = ref(false)

// ── UI Preview: HTML | Figma mode toggle + HTML prompt-edit chat ──
// Default to whichever representation has data (Figma if a real sceneGraph
// exists, else HTML). The user can switch freely with the toggle.
const previewMode = ref(hasRealSceneGraph.value ? 'figma' : 'html')
watch(FIGMA_OFF, (off) => { if (off && !hasRealSceneGraph.value) previewMode.value = 'html' }, { immediate: true })
const htmlChatInput = ref('')
const htmlEditing = ref(false)
const htmlEditError = ref(null)

// Reset preview mode when switching to a different node.
watch(() => props.nodeId, () => {
  previewMode.value = hasRealSceneGraph.value ? 'figma' : 'html'
  htmlChatInput.value = ''
  htmlEditError.value = null
})

async function sendHtmlEdit() {
  const instruction = htmlChatInput.value.trim()
  if (!instruction || htmlEditing.value) return
  await runHtmlGenerate(instruction)
}

async function generateHtmlFromPrompt() {
  // Empty-state generation: no specific instruction, just generate from context.
  await runHtmlGenerate('')
}

async function runHtmlGenerate(instruction) {
  const n = node.value
  if (!n?.id) return
  htmlEditing.value = true
  htmlEditError.value = null
  try {
    const resp = await fetch(`/api/ai-design/html-edit/${n.id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        instruction,
        display_language: localStorage.getItem('app_display_language') || 'ko',
      }),
    })
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}))
      throw new Error(data.detail || `HTML 생성 실패 (${resp.status})`)
    }
    const result = await resp.json()
    const tmpl = result.template
    if (tmpl) {
      if (n.data) n.data = { ...n.data, template: tmpl }
      const storeNode = canvasStore.nodes.find(sn => sn.id === n.id)
      if (storeNode?.data) storeNode.data = { ...storeNode.data, template: tmpl }
      emit('updated')
    }
    htmlChatInput.value = ''
  } catch (e) {
    htmlEditError.value = e?.message || 'HTML 생성에 실패했습니다.'
    console.error('[HtmlEdit]', e)
  } finally {
    htmlEditing.value = false
  }
}

// Reset converting state when switching to a different node
watch(() => props.nodeId, () => {
  if (convertingToDesign.value) {
    convertingToDesign.value = false
    convertPrompt.value = ''
  }
  convertFailed.value = false
})

function startConvertToDesign() {
  convertFailed.value = false
  const n = node.value
  if (!n?.data) return

  const name = n.data.name || 'Wireframe'
  const description = n.data.description || ''
  const attachedTo = n.data.attachedToName || ''
  const attachedType = n.data.attachedToType || ''
  const htmlTemplate = n.data.template || ''

  // Build a prompt that describes the wireframe scenario for AI generation
  let prompt = `Create a wireframe design for "${name}"`
  if (attachedTo) {
    prompt += ` (${attachedType}: ${attachedTo})`
  }
  prompt += '.\n\n'

  if (description) {
    prompt += `Description: ${description}\n\n`
  }

  // Include HTML structure as reference for what to create
  if (htmlTemplate) {
    // Extract meaningful text content from the HTML for context
    const tempDiv = document.createElement('div')
    tempDiv.innerHTML = htmlTemplate
    const textContent = tempDiv.textContent?.trim().slice(0, 800) || ''
    const hasAppbar = htmlTemplate.includes('wf-appbar')
    const hasTable = htmlTemplate.includes('wf-table')
    const hasCard = htmlTemplate.includes('wf-card')
    const hasForm = htmlTemplate.includes('wf-input')
    const hasBtnPrimary = htmlTemplate.includes('wf-btn--primary')

    prompt += 'The wireframe should include:\n'
    if (hasAppbar) prompt += '- A top navigation bar/app bar with title\n'
    if (hasCard) prompt += '- Card components for content sections\n'
    if (hasTable) prompt += '- A data table with columns and rows\n'
    if (hasForm) prompt += '- Form input fields\n'
    if (hasBtnPrimary) prompt += '- Action buttons (primary CTA)\n'

    if (textContent) {
      prompt += `\nContent reference (labels, headers, field names):\n${textContent.slice(0, 500)}\n`
    }
  }

  prompt += '\nIMPORTANT: You MUST use the `render` tool to create the design NOW. Do NOT just describe or plan — call the render tool immediately with JSX code. Start with the top-level Frame, then render child components. Use auto-layout (flex="col"/"row") for organized structure.'

  convertPrompt.value = prompt
  convertingToDesign.value = true
}

async function onConvertComplete(data) {
  const nodeCount = data?.nodes ? Object.keys(data.nodes).length : 0
  if (nodeCount > 2) {
    // Fix orphaned frames before saving (AI may set parentId to "currentPage")
    fixSceneGraphParentage(data)
    await onDesignSave(data)
    convertFailed.value = false
  } else {
    console.warn('[InspectorPanel] AI conversion produced empty SceneGraph, not saving')
    convertFailed.value = true
  }
  convertingToDesign.value = false
  convertPrompt.value = ''
}

function onConvertUpdate(data) {
  if (data?.nodes && Object.keys(data.nodes).length > 2) {
    fixSceneGraphParentage(data)
    onDesignSave(data)
  }
}

// ── Backend wireframe generation (Phase 1: pure backend AI, replaces in-browser open-pencil agent) ──
// Calls POST /api/ai-design/wireframe/{ui_node_id} which streams SSE events.
// On success the backend already persisted the sceneGraph; we re-fetch the node
// to refresh the UI.
const backendGenLoading = ref(false)
const backendGenProgress = ref('')
const backendGenError = ref(null)

async function generateBackendWireframe() {
  const n = node.value
  if (!n?.id) return
  if (backendGenLoading.value) return

  backendGenLoading.value = true
  backendGenProgress.value = '시작…'
  backendGenError.value = null

  try {
    const resp = await fetch(`/api/ai-design/wireframe/${n.id}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    })
    if (!resp.ok || !resp.body) {
      throw new Error(`HTTP ${resp.status}`)
    }
    const reader = resp.body.getReader()
    const dec = new TextDecoder()
    let buf = ''
    let lastEvent = null
    let lastData = null
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      buf += dec.decode(value, { stream: true })
      let idx
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, idx)
        buf = buf.slice(idx + 2)
        const evtLine = block.match(/^event:\s*(.+)$/m)
        const dataLine = block.match(/^data:\s*([\s\S]+)$/m)
        if (!evtLine || !dataLine) continue
        const evtName = evtLine[1].trim()
        let data
        try { data = JSON.parse(dataLine[1]) } catch { continue }
        lastEvent = evtName
        lastData = data
        applyBackendGenEvent(evtName, data)
      }
    }
    if (lastEvent !== 'done' && lastEvent !== 'persist_done') {
      throw new Error(lastData?.message || '스트림이 done 없이 종료되었습니다.')
    }
    await refreshCurrentNodeFromBackend()
  } catch (e) {
    backendGenError.value = e?.message || String(e)
    backendGenProgress.value = `실패: ${backendGenError.value}`
    console.error('[InspectorPanel] backend wireframe generation failed:', e)
    setTimeout(() => { backendGenLoading.value = false }, 4000)
    return
  }

  backendGenProgress.value = '완료'
  setTimeout(() => {
    backendGenLoading.value = false
    backendGenProgress.value = ''
  }, 1500)
}

function applyBackendGenEvent(evtName, data) {
  switch (evtName) {
    case 'context_loaded':
      backendGenProgress.value = `컨텍스트: ${data.displayName || ''}${data.bcName ? ' · ' + data.bcName : ''}`
      break
    case 'llm_step':
      backendGenProgress.value = `LLM 단계 ${data.step}/${data.of}`
      break
    case 'tool_call':
      backendGenProgress.value = `툴 호출: ${data.name}`
      break
    case 'tool_result':
      if (data.ok && data.nodeCount != null) {
        backendGenProgress.value = `툴 결과: ${data.nodeCount}개 노드`
      } else if (!data.ok) {
        backendGenProgress.value = `툴 오류: ${data.error || ''}`
      }
      break
    case 'render_progress':
      backendGenProgress.value = `렌더링 ${data.nodeCount}개 노드`
      break
    case 'persist_done':
      backendGenProgress.value = `저장 완료 (${data.nodeCount}개 노드)`
      break
    case 'done':
      backendGenProgress.value = data.summary || '완료'
      break
    case 'error':
      backendGenError.value = data.message || '오류'
      backendGenProgress.value = `오류: ${backendGenError.value}`
      break
  }
}

async function refreshCurrentNodeFromBackend() {
  const n = node.value
  if (!n?.id) return
  try {
    const r = await fetch(`/api/graph/expand-with-bc/${n.id}`)
    if (!r.ok) return
    const j = await r.json()
    const ui = j.nodes?.find(x => x.id === n.id)
    if (!ui?.sceneGraph) return
    const patch = {
      sceneGraph: ui.sceneGraph,
      designSource: ui.designSource,
      updatedAt: ui.updatedAt,
    }
    if (n.data) n.data = { ...n.data, ...patch }
    const storeNode = canvasStore.nodes?.find(x => x.id === n.id)
    if (storeNode?.data) storeNode.data = { ...storeNode.data, ...patch }
    designEditorKey.value++
  } catch (e) {
    console.warn('[InspectorPanel] failed to refresh node after backend gen:', e)
  }
}

function cancelConvert() {
  convertingToDesign.value = false
  convertPrompt.value = ''
}

function triggerWireframeUpload() {
  wireframeUploadError.value = null
  wireframeFileInputRef.value?.click()
}

async function onWireframeFileSelected(event) {
  const file = event.target.files?.[0]
  if (!file || !node.value?.id) return
  wireframeUploadError.value = null
  wireframeUploading.value = true
  try {
    const form = new FormData()
    form.append('ui_id', node.value.id)
    form.append('file', file)
    form.append('display_language', localStorage.getItem('app_display_language') || 'ko')
    const res = await fetch('/api/chat/ui-wireframe-from-image', {
      method: 'POST',
      body: form
    })
    const data = await res.json().catch(() => ({}))
    if (!res.ok) {
      wireframeUploadError.value = data.detail || res.statusText || 'Wireframe generation failed'
      return
    }
    const template = data.template
    if (template != null) {
      if (canvasStore.isOnCanvas(node.value.id)) {
        canvasStore.patchNodeData(node.value.id, { template })
      } else if (fetchedNodeData.value?.id === node.value.id) {
        fetchedNodeData.value = {
          ...fetchedNodeData.value,
          data: { ...fetchedNodeData.value?.data, template }
        }
      }
    }
    successMsg.value = 'Wireframe updated from screenshot'
    setTimeout(() => { successMsg.value = '' }, 3000)
  } catch (e) {
    wireframeUploadError.value = e?.message || 'Upload failed'
  } finally {
    wireframeUploading.value = false
    event.target.value = ''
  }
}

function addGWT() {
  // Legacy function - use addGWTSet instead
  addGWTSet()
}

function addGWTSet() {
  // Get the referenced nodes from the first set (if exists) or from node data
  const firstSet = form.value.gwtSets[0]
  const nodeData = node.value?.data
  
  // Use referenced nodes from first set if available, otherwise create new
  // All rows share the same referenced nodes, only fieldValues differ
  const newRow = {
    given: firstSet?.given ? { 
      ...firstSet.given, 
      fieldValues: {} // Empty fieldValues for new test case
    } : (nodeData?.given ? { 
      ...nodeData.given, 
      fieldValues: {} 
    } : null),
    when: firstSet?.when ? { 
      ...firstSet.when, 
      fieldValues: {} 
    } : (nodeData?.when ? { 
      ...nodeData.when, 
      fieldValues: {} 
    } : null),
    then: firstSet?.then ? { 
      ...firstSet.then, 
      fieldValues: {} 
    } : (nodeData?.then ? { 
      ...nodeData.then, 
      fieldValues: {} 
    } : null)
  }
  
  // 043-fix — push 대신 새 배열로 재할당한다. snapshotFromNode 가 form/initial 에 같은
  // gwtSets 배열 참조를 공유시켜(얕은 {...snap} 전개), 제자리 push 는 initial 도 같이 바꿔
  // dirtyFields 가 시나리오 추가를 감지하지 못한다(저장 버튼 비활성). 새 배열이면 참조가
  // 갈라져 변경이 감지된다.
  form.value.gwtSets = [...form.value.gwtSets, newRow]

  // Update backward compatibility fields (use first row)
  if (form.value.gwtSets.length === 1) {
    if (newRow.given) {
      form.value.given = newRow.given
    }
    if (newRow.when) {
      form.value.when = newRow.when
    }
    if (newRow.then) {
      form.value.then = newRow.then
    }
  }
}

function removeGWTSet(rowIndex) {
  if (rowIndex >= 0 && rowIndex < form.value.gwtSets.length) {
    // 043-fix — splice 대신 새 배열로 재할당(addGWTSet 와 동일 이유: initial 과의 공유 참조
    // 분리 → 시나리오 삭제가 dirty 로 감지됨).
    form.value.gwtSets = form.value.gwtSets.filter((_, i) => i !== rowIndex)

    // Update backward compatibility fields
    if (form.value.gwtSets.length > 0) {
      const firstSet = form.value.gwtSets[0]
      form.value.given = firstSet.given
      form.value.when = firstSet.when
      form.value.then = firstSet.then
    } else {
      form.value.given = null
      form.value.when = null
      form.value.then = null
    }
  }
}

// Get properties from referenced node (including enumerations and value objects)
function getReferencedNodeProperties(referencedNodeId, referencedNodeType) {
  if (!referencedNodeId || !referencedNodeType) return []
  
  // Try to find node in canvas store
  const canvasNode = canvasStore.nodes.find(n => n.id === referencedNodeId)
  if (!canvasNode || !canvasNode.data) return []
  
  const data = canvasNode.data
  const result = []
  
  // Add regular properties
  const props = Array.isArray(data.properties) ? data.properties : []
  props.forEach(p => {
    result.push({
      id: String(p?.id || ''),
      name: String(p?.name ?? ''),
      displayName: String(p?.displayName ?? ''),
      type: String(p?.type ?? ''),
      description: String(p?.description ?? ''),
      isKey: Boolean(p?.isKey),
      isForeignKey: Boolean(p?.isForeignKey),
      isRequired: Boolean(p?.isRequired),
      isReadOnly: false,
      fieldType: 'property',
      parentType: String(p?.parentType ?? data?.type ?? ''),
      parentId: String(p?.parentId ?? referencedNodeId ?? '')
    })
  })
  
  // Add enumerations (read-only)
  const enums = Array.isArray(data.enumerations) ? data.enumerations : []
  enums.forEach((e, idx) => {
    if (e && e.name) {
      result.push({
        id: `enum-${e.name}-${idx}`,
        name: String(e.name ?? ''),
        displayName: String(e.displayName ?? e.alias ?? ''),
        type: 'Enum',
        description: String(e.alias ?? ''),
        isKey: false,
        isForeignKey: false,
        isRequired: false,
        isReadOnly: true,
        fieldType: 'enum',
        parentType: String(data?.type ?? ''),
        parentId: String(referencedNodeId ?? ''),
        enumItems: Array.isArray(e.items) ? e.items : []
      })
    }
  })
  
  // Add value objects (read-only)
  const vos = Array.isArray(data.valueObjects) ? data.valueObjects : []
  vos.forEach((vo, idx) => {
    if (vo && vo.name) {
      result.push({
        id: `vo-${vo.name}-${idx}`,
        name: String(vo.name ?? ''),
        displayName: String(vo.displayName ?? vo.alias ?? ''),
        type: 'ValueObject',
        description: String(vo.alias ?? ''),
        isKey: false,
        isForeignKey: false,
        isRequired: false,
        isReadOnly: true,
        fieldType: 'valueObject',
        referencedAggregateName: vo.referencedAggregateName || null,
        parentType: String(data?.type ?? ''),
        parentId: String(referencedNodeId ?? ''),
        voFields: Array.isArray(vo.fields) ? vo.fields : []
      })
    }
  })
  
  return result
}

// Get available properties for a GWT type (given/when/then)
function getGWTDescription(gwtSet) {
  // Extract scenario description from the first Given's description
  // The scenario description is stored at the beginning of the description
  // Only show if it looks like a business flow description (not fallback/hardcoded)
  if (!gwtSet || !gwtSet.given || !gwtSet.given.description) return null
  
  const desc = gwtSet.given.description
  // If description contains newline, take the first part (scenario description)
  const lines = desc.split('\n')
  const firstLine = lines[0].trim()
  
  if (!firstLine) return null
  
  // Filter out hardcoded fallback descriptions
  const fallbackPatterns = [
    /^Command .+ is available$/i,
    /^Aggregate .+ handles this command$/i,
    /^Event .+ is emitted$/i,
    /^Event .+ triggers this policy$/i,
    /^Aggregate .+ handles the invoked command$/i,
    /^Event .+ is emitted by the invoked command$/i,
  ]
  
  // Check if it matches any fallback pattern
  const isFallback = fallbackPatterns.some(pattern => pattern.test(firstLine))
  if (isFallback) return null
  
  // Check if it looks like a business flow description
  // Business flow descriptions are typically longer and more descriptive
  // They often contain words like "Happy path", "Scenario", "When", "User", etc.
  const businessFlowIndicators = [
    /happy path/i,
    /scenario/i,
    /when .+ then/i,
    /user .+ successfully/i,
    /policy triggers when/i,
    /successfully invokes/i,
  ]
  
  const looksLikeBusinessFlow = businessFlowIndicators.some(pattern => pattern.test(firstLine))
  
  // If it's short and doesn't look like business flow, it's probably just a technical description
  if (firstLine.length < 30 && !looksLikeBusinessFlow) return null
  
  return firstLine
}

function getAvailableProperties(gwtSet, type) {
  const gwt = gwtSet[type]
  if (!gwt || !gwt.referencedNodeId || !gwt.referencedNodeType) return []
  
  return getReferencedNodeProperties(gwt.referencedNodeId, gwt.referencedNodeType)
}

// Cache for Policy relationship data
const policyRelationsCache = ref({})

// Fetch Policy relationships from API
async function fetchPolicyRelations(policyId) {
  if (policyRelationsCache.value[policyId]) {
    return policyRelationsCache.value[policyId]
  }
  
  try {
    const response = await fetch(`/api/graph/expand/${policyId}`)
    if (!response.ok) return null
    
    const data = await response.json()
    const policyNode = data.nodes?.find(n => n.id === policyId && n.type === 'Policy')
    if (!policyNode) return null
    
    // Extract relationships from the response
    const relationships = data.relationships || []
    const triggerEvents = relationships
      .filter(r => r.target === policyId && r.type === 'TRIGGERS')
      .map(r => {
        const eventNode = data.nodes?.find(n => n.id === r.source && n.type === 'Event')
        return terminologyStore.ubiquitousLanguageMode ? (eventNode?.displayName || eventNode?.name || null) : (eventNode?.name || null)
      })
      .filter(Boolean)
    
    const invokeRel = relationships.find(r => r.source === policyId && r.type === 'INVOKES')
    const commandNode = invokeRel ? data.nodes?.find(n => n.id === invokeRel.target && n.type === 'Command') : null
    
    const hasCommandRel = commandNode ? relationships.find(r => r.target === commandNode.id && r.type === 'HAS_COMMAND') : null
    const aggregateNode = hasCommandRel ? data.nodes?.find(n => n.id === hasCommandRel.source && n.type === 'Aggregate') : null
    
    const emitsRel = commandNode ? relationships.find(r => r.source === commandNode.id && r.type === 'EMITS') : null
    const eventNode = emitsRel ? data.nodes?.find(n => n.id === emitsRel.target && n.type === 'Event') : null
    
    const result = {
      triggerEvents,
      aggregateName: terminologyStore.ubiquitousLanguageMode ? (aggregateNode?.displayName || aggregateNode?.name || null) : (aggregateNode?.name || null),
      eventName: terminologyStore.ubiquitousLanguageMode ? (eventNode?.displayName || eventNode?.name || null) : (eventNode?.name || null)
    }
    
    policyRelationsCache.value[policyId] = result
    return result
  } catch (error) {
    console.error('Failed to fetch Policy relations:', error)
    return null
  }
}

// Get Policy mapped objects from API (when GWT not yet generated)
const policyMappedGiven = ref(null)
const policyMappedWhen = ref(null)
const policyMappedThen = ref(null)

watch(() => node.value?.id, async (policyId) => {
  if (nodeLabel.value === 'Policy' && policyId) {
    const relations = await fetchPolicyRelations(policyId)
    if (relations) {
      policyMappedGiven.value = relations.triggerEvents.length > 0 
        ? relations.triggerEvents.map(name => `Event: ${name}`).join(', ')
        : null
      policyMappedWhen.value = relations.aggregateName ? `Aggregate: ${relations.aggregateName}` : null
      policyMappedThen.value = relations.eventName ? `Event: ${relations.eventName}` : null
    } else {
      policyMappedGiven.value = null
      policyMappedWhen.value = null
      policyMappedThen.value = null
    }
  } else {
    policyMappedGiven.value = null
    policyMappedWhen.value = null
    policyMappedThen.value = null
  }
}, { immediate: true })

function getPolicyMappedGiven() {
  return policyMappedGiven.value
}

function getPolicyMappedWhen() {
  return policyMappedWhen.value
}

function getPolicyMappedThen() {
  return policyMappedThen.value
}

// Get properties that are already in fieldValues
function getUsedProperties(gwtSet, type) {
  const gwt = gwtSet[type]
  if (!gwt || !gwt.fieldValues) return []
  return Object.keys(gwt.fieldValues)
}

// Get unused properties (available but not yet used)
function getUnusedProperties(gwtSet, type) {
  const available = getAvailableProperties(gwtSet, type)
  const used = getUsedProperties(gwtSet, type)
  return available.filter(prop => !used.includes(prop.name))
}

// Get all field names from Given/When/Then (union of all)
function getAllFieldNames(gwtSet) {
  const fields = new Set()
  
  if (gwtSet.given?.fieldValues) {
    Object.keys(gwtSet.given.fieldValues).forEach(f => fields.add(f))
  }
  if (gwtSet.when?.fieldValues) {
    Object.keys(gwtSet.when.fieldValues).forEach(f => fields.add(f))
  }
  if (gwtSet.then?.fieldValues) {
    Object.keys(gwtSet.then.fieldValues).forEach(f => fields.add(f))
  }
  
  return Array.from(fields).sort()
}

// Get all available properties from all referenced nodes (Given/When/Then)
function getAllAvailableProperties(gwtSet) {
  const allProps = new Set()
  
  const givenProps = getAvailableProperties(gwtSet, 'given')
  const whenProps = getAvailableProperties(gwtSet, 'when')
  const thenProps = getAvailableProperties(gwtSet, 'then')
  
  givenProps.forEach(p => allProps.add(p.name))
  whenProps.forEach(p => allProps.add(p.name))
  thenProps.forEach(p => allProps.add(p.name))
  
  return Array.from(allProps)
}

// Check if there are unused properties
function hasUnusedProperties(gwtSet) {
  const allAvailable = getAllAvailableProperties(gwtSet)
  const allUsed = getAllFieldNames(gwtSet)
  return allAvailable.some(prop => !allUsed.includes(prop))
}

// Add all fields to the set (adds to all Given/When/Then that have the property)
function addAllFieldsToSet(gwtSet) {
  const allAvailable = getAllAvailableProperties(gwtSet)
  const allUsed = getAllFieldNames(gwtSet)
  const unused = allAvailable.filter(prop => !allUsed.includes(prop))
  
  // Add to Given if it exists
  if (gwtSet.given) {
    if (!gwtSet.given.fieldValues) gwtSet.given.fieldValues = {}
    const givenProps = getAvailableProperties(gwtSet, 'given')
    givenProps.forEach(prop => {
      if (unused.includes(prop.name) && !gwtSet.given.fieldValues[prop.name]) {
        gwtSet.given.fieldValues[prop.name] = ''
      }
    })
  }
  
  // Add to When if it exists
  if (gwtSet.when) {
    if (!gwtSet.when.fieldValues) gwtSet.when.fieldValues = {}
    const whenProps = getAvailableProperties(gwtSet, 'when')
    whenProps.forEach(prop => {
      if (unused.includes(prop.name) && !gwtSet.when.fieldValues[prop.name]) {
        gwtSet.when.fieldValues[prop.name] = ''
      }
    })
  }
  
  // Add to Then if it exists
  if (gwtSet.then) {
    if (!gwtSet.then.fieldValues) gwtSet.then.fieldValues = {}
    const thenProps = getAvailableProperties(gwtSet, 'then')
    thenProps.forEach(prop => {
      if (unused.includes(prop.name) && !gwtSet.then.fieldValues[prop.name]) {
        gwtSet.then.fieldValues[prop.name] = ''
      }
    })
  }
  
  // If no properties available at all, add a generic field
  if (unused.length === 0 && getAllFieldNames(gwtSet).length === 0) {
    const fieldName = `field_${Date.now()}`
    if (gwtSet.given) {
      if (!gwtSet.given.fieldValues) gwtSet.given.fieldValues = {}
      gwtSet.given.fieldValues[fieldName] = ''
    }
  }
}

// Remove field from all Given/When/Then
function removeFieldFromSet(gwtSet, fieldName) {
  if (gwtSet.given?.fieldValues) {
    delete gwtSet.given.fieldValues[fieldName]
  }
  if (gwtSet.when?.fieldValues) {
    delete gwtSet.when.fieldValues[fieldName]
  }
  if (gwtSet.then?.fieldValues) {
    delete gwtSet.then.fieldValues[fieldName]
  }
}

// Update field value safely
function updateFieldValue(gwtSet, type, fieldName, value) {
  if (!gwtSet[type]) {
    gwtSet[type] = { fieldValues: {} }
  }
  if (!gwtSet[type].fieldValues) {
    gwtSet[type].fieldValues = {}
  }
  gwtSet[type].fieldValues[fieldName] = value
}

function addFieldValue(gwtType) {
  const gwt = form.value[gwtType]
  if (!gwt) return
  if (!gwt.fieldValues) {
    gwt.fieldValues = {}
  }
  const newKey = `field_${Object.keys(gwt.fieldValues).length + 1}`
  gwt.fieldValues[newKey] = ''
}

function removeFieldValue(gwtType, key) {
  const gwt = form.value[gwtType]
  if (!gwt || !gwt.fieldValues) return
  delete gwt.fieldValues[key]
}

function removeGWT() {
  // Remove all GWT sets
  form.value.gwtSets = []
  form.value.given = null
  form.value.when = null
  form.value.then = null
}

// Format field value for display (handle objects, arrays, etc.)
function formatFieldValue(value) {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  if (Array.isArray(value)) return JSON.stringify(value)
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

// Get appropriate input type based on property type
function getInputTypeForProperty(prop) {
  if (!prop) return 'text'
  
  // Check if it's an Enum (fieldType or type)
  if (prop.fieldType === 'enum' || (prop.type && String(prop.type).toLowerCase() === 'enum')) {
    return 'select'
  }
  
  // Check if it's a ValueObject
  if (prop.fieldType === 'valueObject' || (prop.type && String(prop.type).toLowerCase() === 'valueobject')) {
    return 'text' // ValueObject will be displayed as JSON string with edit button
  }
  
  if (!prop.type) return 'text'
  
  const type = String(prop.type).toLowerCase()
  
  if (type.includes('int') || type.includes('long') || type === 'integer') {
    return 'number'
  }
  if (type.includes('decimal') || type.includes('bigdecimal') || type.includes('double') || type.includes('float')) {
    return 'number'
  }
  if (type.includes('boolean') || type === 'bool') {
    return 'checkbox'
  }
  if (type.includes('date') && !type.includes('time')) {
    return 'date'
  }
  if (type.includes('datetime') || type.includes('timestamp') || (type.includes('date') && type.includes('time'))) {
    return 'datetime-local'
  }
  if (type.includes('time') && !type.includes('date')) {
    return 'time'
  }
  
  return 'text'
}

// Format field value for input (preserve type for number inputs)
function formatFieldValueForInput(value, prop) {
  if (value === null || value === undefined) return ''
  
  // Check if it's a ValueObject
  if (prop?.fieldType === 'valueObject' || (prop?.type && String(prop.type).toLowerCase() === 'valueobject')) {
    // ValueObject should be displayed as JSON string
    if (typeof value === 'object') {
      return JSON.stringify(value, null, 2)
    }
    if (typeof value === 'string') {
      // Try to parse and reformat if it's already JSON
      try {
        const parsed = JSON.parse(value)
        return JSON.stringify(parsed, null, 2)
      } catch {
        return value
      }
    }
    return String(value)
  }
  
  const type = prop?.type ? String(prop.type).toLowerCase() : ''
  
  // For number types, preserve as number string (no quotes)
  if (type.includes('int') || type.includes('long') || type === 'integer' || 
      type.includes('decimal') || type.includes('bigdecimal') || type.includes('double') || type.includes('float')) {
    if (typeof value === 'number') return String(value)
    if (typeof value === 'string') {
      // Remove quotes if present
      const unquoted = value.replace(/^["']|["']$/g, '')
      // Try to parse as number
      const num = parseFloat(unquoted)
      if (!isNaN(num)) return String(num)
      return unquoted
    }
    return String(value)
  }
  
  // For boolean, convert to boolean string
  if (type.includes('boolean') || type === 'bool') {
    if (typeof value === 'boolean') return value
    if (typeof value === 'string') {
      const lower = value.toLowerCase().replace(/^["']|["']$/g, '')
      return lower === 'true' ? 'true' : 'false'
    }
    return String(value)
  }
  
  // For date/datetime, format appropriately
  if (type.includes('date') || type.includes('time')) {
    if (typeof value === 'string') {
      // Remove quotes if present
      return value.replace(/^["']|["']$/g, '')
    }
    return String(value)
  }
  
  // For strings and others, use formatFieldValue
  return formatFieldValue(value)
}

// Get placeholder based on property type
function getPlaceholderForProperty(prop) {
  if (!prop || !prop.type) return 'N/A'
  
  // Check if it's an Enum
  if (prop.fieldType === 'enum' || String(prop.type).toLowerCase() === 'enum') {
    const items = Array.isArray(prop.enumItems) && prop.enumItems.length > 0 
      ? prop.enumItems.join(', ') 
      : 'enum value'
    return `Select: ${items}`
  }
  
  // Check if it's a ValueObject
  if (prop.fieldType === 'valueObject' || String(prop.type).toLowerCase() === 'valueobject') {
    const fields = Array.isArray(prop.voFields) && prop.voFields.length > 0
      ? prop.voFields.map(f => `${f.name || ''}: ${f.type || ''}`).join(', ')
      : 'fields'
    return `JSON: {"${fields}"}`
  }
  
  const type = String(prop.type).toLowerCase()
  
  if (type.includes('int') || type.includes('long') || type === 'integer') {
    return '123'
  }
  if (type.includes('decimal') || type.includes('bigdecimal') || type.includes('double') || type.includes('float')) {
    return '100.50'
  }
  if (type.includes('boolean') || type === 'bool') {
    return 'true/false'
  }
  if (type.includes('date') && !type.includes('time')) {
    return '2024-01-15'
  }
  if (type.includes('datetime') || type.includes('timestamp')) {
    return '2024-01-15T10:30:00'
  }
  if (type.includes('uuid')) {
    return '550e8400-e29b-41d4-a716-446655440000'
  }
  
  return 'N/A'
}

// Parse boolean value from various formats
function parseBooleanValue(value) {
  if (value === null || value === undefined) return false
  if (typeof value === 'boolean') return value
  if (typeof value === 'string') {
    const lower = value.toLowerCase().replace(/^["']|["']$/g, '')
    return lower === 'true' || lower === '1'
  }
  if (typeof value === 'number') return value !== 0
  return Boolean(value)
}

const showGWTDetailModal = ref(false)
const selectedGWTSetIndex = ref(0)

// --- GWT detail modal: layout mode (table | card) ---
const GWT_LAYOUT_KEY = 'gwt-detail-layout-mode'
const gwtLayoutMode = ref(
  (typeof localStorage !== 'undefined' && localStorage.getItem(GWT_LAYOUT_KEY)) || 'card'
)
watch(gwtLayoutMode, (mode) => {
  try {
    localStorage.setItem(GWT_LAYOUT_KEY, mode)
  } catch {
    /* ignore storage failures */
  }
})

// --- Card layout: logical-name label for a property ---
function gwtPropLabel(prop) {
  if (!prop) return ''
  return prop.displayName || prop.name || ''
}

// Section keys (given/when/then) that actually exist on a test case.
function gwtSectionKeys(gwtSet) {
  return ['given', 'when', 'then'].filter((k) => gwtSet && gwtSet[k])
}

function gwtSectionTitle(sec) {
  return sec ? sec.charAt(0).toUpperCase() + sec.slice(1) : ''
}

function gwtSectionSubtitle(gwtSet, sec) {
  if (sec === 'given' && nodeLabel.value === 'Policy') {
    return getPolicyMappedGiven() || gwtSet?.given?.name || ''
  }
  return gwtSet?.[sec]?.name || ''
}

// Which section (given/when/then) references the Aggregate, if any.
function getAggregateSection(gwtSet) {
  for (const k of ['given', 'when', 'then']) {
    if (gwtSet?.[k]?.referencedNodeType === 'Aggregate') return k
  }
  return null
}

// Candidate properties for a card section (metadata source + picker grouping).
// The `then` section additionally offers the Aggregate's properties so a
// scenario can assert the resulting aggregate state next to the emitted event.
function getCardCandidateProps(gwtSet, type) {
  const own = getAvailableProperties(gwtSet, type).map((p) => ({ ...p, source: 'self' }))
  if (type !== 'then') return own
  const aggSec = getAggregateSection(gwtSet)
  if (!aggSec || aggSec === 'then') return own
  const seen = new Set(own.map((p) => p.name))
  const aggProps = getAvailableProperties(gwtSet, aggSec)
    .filter((p) => !seen.has(p.name))
    .map((p) => ({ ...p, source: 'aggregate' }))
  return [...own, ...aggProps]
}

// Resolve property metadata for values already present in fieldValues.
// Falls back to a minimal String descriptor for ad-hoc fields with no schema.
function getCardSectionProps(gwtSet, type) {
  const gwt = gwtSet?.[type]
  if (!gwt || !gwt.fieldValues) return []
  const candidates = getCardCandidateProps(gwtSet, type)
  return Object.keys(gwt.fieldValues).map((name) => {
    const meta = candidates.find((p) => p.name === name)
    return (
      meta || {
        id: name,
        name,
        displayName: '',
        type: 'String',
        fieldType: 'property',
        enumItems: [],
        source: 'self',
      }
    )
  })
}

// Unused candidate properties for a card section's "add property" picker.
function getCardUnusedProps(gwtSet, type) {
  const used = new Set(Object.keys(gwtSet?.[type]?.fieldValues || {}))
  return getCardCandidateProps(gwtSet, type).filter((p) => !used.has(p.name))
}

// Add an unused property to a card section (seeds an empty value).
function addPropertyToCard(gwtSet, type, propName) {
  if (!propName) return
  updateFieldValue(gwtSet, type, propName, '')
}

// Remove a property from a single card section.
function removePropertyFromCard(gwtSet, type, propName) {
  if (gwtSet?.[type]?.fieldValues) {
    delete gwtSet[type].fieldValues[propName]
  }
}

// Which section's "add property" picker is open: `${rowIndex}:${type}` or null.
const gwtCardPickerKey = ref(null)
function toggleCardPicker(rowIndex, type) {
  const key = `${rowIndex}:${type}`
  gwtCardPickerKey.value = gwtCardPickerKey.value === key ? null : key
}

// --- Card layout: natural-language -> GWT field values ---
const gwtNlText = ref({}) // rowIndex -> input string
const gwtNlBusy = ref({}) // rowIndex -> bool
const gwtNlError = ref({}) // rowIndex -> error string
const gwtNlNotice = ref({}) // rowIndex -> success notice string ("N개 필드를 채웠어요.")
// rowIndex -> { scenario, givenFieldValues, whenFieldValues, thenFieldValues }
// 입력이 모호해 아무 필드도 못 채웠을 때, 백엔드가 제시한 구체화된 추천 시나리오.
// 이 값이 있으면 카드에 "추천 시나리오로 생성할까요? 네/아니오" 확인 패널을 띄운다.
const gwtNlSuggestion = ref({})

function sectionPayloadForNL(gwtSet, type) {
  const gwt = gwtSet?.[type]
  if (!gwt || !gwt.referencedNodeId) return null
  return {
    name: gwt.name || '',
    properties: getAvailableProperties(gwtSet, type).map((p) => ({
      name: p.name,
      displayName: p.displayName || '',
      type: p.type || 'String',
      enumItems: Array.isArray(p.enumItems) ? p.enumItems : [],
    })),
  }
}

// 파싱된 값들을 한 섹션의 fieldValues 에 병합하고 **적용한 필드 수**를 반환한다.
function applyParsedValues(gwtSet, type, values) {
  if (!values || typeof values !== 'object' || !gwtSet?.[type]) return 0
  if (!gwtSet[type].fieldValues) gwtSet[type].fieldValues = {}
  let applied = 0
  for (const [key, value] of Object.entries(values)) {
    gwtSet[type].fieldValues[key] = value
    applied += 1
  }
  return applied
}

// 세 섹션에 결과를 적용하고 총 적용 필드 수를 돌려준다.
function applyAllSections(gwtSet, data) {
  return (
    applyParsedValues(gwtSet, 'given', data?.givenFieldValues) +
    applyParsedValues(gwtSet, 'when', data?.whenFieldValues) +
    applyParsedValues(gwtSet, 'then', data?.thenFieldValues)
  )
}

async function applyNLToCard(rowIndex) {
  const gwtSet = form.value.gwtSets?.[rowIndex]
  const text = (gwtNlText.value[rowIndex] || '').trim()
  if (!gwtSet || !text) return

  gwtNlBusy.value = { ...gwtNlBusy.value, [rowIndex]: true }
  gwtNlError.value = { ...gwtNlError.value, [rowIndex]: '' }
  gwtNlNotice.value = { ...gwtNlNotice.value, [rowIndex]: '' }
  gwtNlSuggestion.value = { ...gwtNlSuggestion.value, [rowIndex]: null }
  try {
    const res = await fetch('/api/graph/gwt/parse-nl', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text,
        given: sectionPayloadForNL(gwtSet, 'given'),
        when: sectionPayloadForNL(gwtSet, 'when'),
        then: sectionPayloadForNL(gwtSet, 'then'),
      }),
    })
    const data = await safeJson(res)
    if (!res.ok || !data?.success) {
      throw new Error(data?.detail || '자연어 해석 실패')
    }
    const applied = applyAllSections(gwtSet, data)
    if (applied > 0) {
      // 구체적인 시나리오 → 필드를 채우고 입력창을 비운다(기존 정상 동작).
      gwtNlText.value = { ...gwtNlText.value, [rowIndex]: '' }
      gwtNlNotice.value = { ...gwtNlNotice.value, [rowIndex]: `${applied}개 필드를 채웠어요.` }
    } else if (data.suggestion?.scenario) {
      // 모호한 시나리오 → 구체화된 추천 시나리오로 생성할지 확인 패널을 띄운다(입력 보존).
      gwtNlSuggestion.value = { ...gwtNlSuggestion.value, [rowIndex]: data.suggestion }
    } else {
      // 추천도 만들지 못함 → 입력 보존 + 안내.
      gwtNlError.value = {
        ...gwtNlError.value,
        [rowIndex]: '입력된 시나리오가 구체적이지 않습니다. 수량·상품 등 구체적인 값을 포함해 다시 시도해 보세요.',
      }
    }
  } catch (err) {
    gwtNlError.value = { ...gwtNlError.value, [rowIndex]: err?.message || String(err) }
  } finally {
    gwtNlBusy.value = { ...gwtNlBusy.value, [rowIndex]: false }
  }
}

// 추천 시나리오 "네": 추천 값으로 Given/When/Then 을 채우고 입력창을 비운다.
function acceptNlSuggestion(rowIndex) {
  const gwtSet = form.value.gwtSets?.[rowIndex]
  const suggestion = gwtNlSuggestion.value[rowIndex]
  if (!gwtSet || !suggestion) return
  const applied = applyAllSections(gwtSet, suggestion)
  gwtNlSuggestion.value = { ...gwtNlSuggestion.value, [rowIndex]: null }
  gwtNlText.value = { ...gwtNlText.value, [rowIndex]: '' }
  gwtNlNotice.value = {
    ...gwtNlNotice.value,
    [rowIndex]: applied > 0 ? `추천 시나리오로 ${applied}개 필드를 채웠어요.` : '',
  }
}

// 추천 시나리오 "아니오": 입력창을 그대로 보존한 채 확인 패널만 닫는다.
function declineNlSuggestion(rowIndex) {
  gwtNlSuggestion.value = { ...gwtNlSuggestion.value, [rowIndex]: null }
}

// ValueObject editor modal state
const voEditorModal = ref({
  open: false,
  gwtSet: null,
  gwtType: null, // 'given', 'when', 'then'
  propName: null,
  prop: null, // prop object with voFields
  currentValue: null, // current JSON value
  fieldValues: {} // field name -> value mapping for editing
})

// Resolve the expected Given/When/Then referenced nodes from canvas relationships.
//   Command: given = owning Aggregate, when = the Command, then = emitted Event.
//   Policy:  given = trigger Event, when = invoked Command's Aggregate, then = emitted Event.
function resolveGWTRefsFromCanvas() {
  const current = node.value
  const empty = { given: null, when: null, then: null }
  if (!current) return empty

  const typeOf = (n) => normalizeNodeLabel(n?.data?.type || n?.type)
  const edgeIs = (e, type) =>
    e.data?.edgeType === type ||
    e.data?.type === type ||
    (e.label || '').toLowerCase() === type.toLowerCase()
  const findNode = (id, type) =>
    canvasStore.nodes.find((n) => n.id === id && typeOf(n) === type) || null
  const nameOf = (n) =>
    !n
      ? ''
      : terminologyStore.ubiquitousLanguageMode
        ? n.data?.displayName || n.data?.name || n.name || ''
        : n.data?.name || n.name || ''
  const refPart = (n, type) =>
    n ? { name: nameOf(n), referencedNodeId: n.id, referencedNodeType: type } : null

  if (nodeLabel.value === 'Command') {
    const cmdId = current.id
    const hasCmdEdge = canvasStore.edges.find((e) => e.target === cmdId && edgeIs(e, 'HAS_COMMAND'))
    const aggregateNode = hasCmdEdge ? findNode(hasCmdEdge.source, 'Aggregate') : null
    const emitsEdge = canvasStore.edges.find((e) => e.source === cmdId && edgeIs(e, 'EMITS'))
    const eventNode = emitsEdge ? findNode(emitsEdge.target, 'Event') : null
    return {
      given: refPart(aggregateNode, 'Aggregate'),
      when: { name: nameOf(current), referencedNodeId: cmdId, referencedNodeType: 'Command' },
      then: refPart(eventNode, 'Event'),
    }
  }

  if (nodeLabel.value === 'Policy') {
    const polId = current.id
    const triggerEdge = canvasStore.edges.find((e) => e.target === polId && edgeIs(e, 'TRIGGERS'))
    const triggerEvent = triggerEdge ? findNode(triggerEdge.source, 'Event') : null
    const invokeEdge = canvasStore.edges.find((e) => e.source === polId && edgeIs(e, 'INVOKES'))
    const commandNode = invokeEdge ? findNode(invokeEdge.target, 'Command') : null
    const hasCmdEdge = commandNode
      ? canvasStore.edges.find((e) => e.target === commandNode.id && edgeIs(e, 'HAS_COMMAND'))
      : null
    const aggregateNode = hasCmdEdge ? findNode(hasCmdEdge.source, 'Aggregate') : null
    const emitsEdge = commandNode
      ? canvasStore.edges.find((e) => e.source === commandNode.id && edgeIs(e, 'EMITS'))
      : null
    const eventNode = emitsEdge ? findNode(emitsEdge.target, 'Event') : null
    return {
      given: refPart(triggerEvent, 'Event'),
      when: refPart(aggregateNode, 'Aggregate'),
      then: refPart(eventNode, 'Event'),
    }
  }

  return empty
}

// Fill in missing/incomplete section refs on every test case from the canvas,
// without touching fieldValues the user or LLM already populated. This recovers
// e.g. a `then` Event that was unlinked when the GWT bundle was first generated.
function repairGWTRefs() {
  const resolved = resolveGWTRefsFromCanvas()
  if (!resolved.given && !resolved.when && !resolved.then) return

  if (!form.value.gwtSets || form.value.gwtSets.length === 0) {
    form.value.gwtSets = [
      {
        given: resolved.given ? { ...resolved.given, fieldValues: {} } : null,
        when: resolved.when ? { ...resolved.when, fieldValues: {} } : null,
        then: resolved.then ? { ...resolved.then, fieldValues: {} } : null,
      },
    ]
    return
  }

  for (const set of form.value.gwtSets) {
    for (const sec of ['given', 'when', 'then']) {
      const ref = resolved[sec]
      if (!ref) continue
      const existing = set[sec]
      if (!existing) {
        set[sec] = { ...ref, fieldValues: {} }
      } else if (!existing.referencedNodeId || !existing.referencedNodeType) {
        existing.referencedNodeId = ref.referencedNodeId
        existing.referencedNodeType = ref.referencedNodeType
        if (!existing.name) existing.name = ref.name
        if (!existing.fieldValues) existing.fieldValues = {}
      }
    }
  }
}

function openGWTDetailModal(setIndex = null) {
  if (setIndex !== null) {
    selectedGWTSetIndex.value = setIndex
  }
  repairGWTRefs()
  showGWTDetailModal.value = true
}

function closeGWTDetailModal() {
  showGWTDetailModal.value = false
  selectedGWTSetIndex.value = 0
}

// Open ValueObject editor modal
function openVoEditor(gwtSet, gwtType, propName, prop) {
  const currentValue = gwtSet[gwtType]?.fieldValues?.[propName]
  let fieldValues = {}
  
  // Parse current JSON value to field values
  if (currentValue) {
    try {
      const parsed = typeof currentValue === 'string' ? JSON.parse(currentValue) : currentValue
      if (typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)) {
        fieldValues = parsed
      }
    } catch (e) {
      // If parsing fails, start with empty object
    }
  }
  
  // Get VO fields from prop.voFields
  const voFields = (prop?.voFields && Array.isArray(prop.voFields) && prop.voFields.length > 0) 
    ? prop.voFields 
    : []
  
  // Initialize field values for all VO fields (preserve existing, set defaults for new)
  const initializedFieldValues = {}
  voFields.forEach(field => {
    const fieldName = field.name || ''
    if (fieldName) {
      if (fieldValues.hasOwnProperty(fieldName)) {
        // Preserve existing value
        initializedFieldValues[fieldName] = fieldValues[fieldName]
      } else {
        // Set default value based on type
        const fieldType = (field.type || 'String').toLowerCase()
        if (fieldType.includes('int') || fieldType.includes('long') || fieldType === 'integer') {
          initializedFieldValues[fieldName] = 0
        } else if (fieldType.includes('decimal') || fieldType.includes('bigdecimal') || fieldType.includes('double') || fieldType.includes('float')) {
          initializedFieldValues[fieldName] = 0.0
        } else if (fieldType.includes('boolean') || fieldType === 'bool') {
          initializedFieldValues[fieldName] = false
        } else {
          initializedFieldValues[fieldName] = ''
        }
      }
    }
  })
  
  voEditorModal.value = {
    open: true,
    gwtSet,
    gwtType,
    propName,
    prop,
    currentValue,
    fieldValues: initializedFieldValues
  }
}

// Close ValueObject editor modal
function closeVoEditor() {
  voEditorModal.value.open = false
}

// Save ValueObject editor changes
function saveVoEditor() {
  if (!voEditorModal.value.gwtSet || !voEditorModal.value.gwtType || !voEditorModal.value.propName) return
  
  // Convert fieldValues to JSON object
  const voObject = { ...voEditorModal.value.fieldValues }
  
  // Update fieldValues
  updateFieldValue(
    voEditorModal.value.gwtSet,
    voEditorModal.value.gwtType,
    voEditorModal.value.propName,
    JSON.stringify(voObject)
  )
  
  closeVoEditor()
}

// Get input type for VO field based on field type
function getVoFieldInputType(fieldType) {
  if (!fieldType) return 'text'
  const type = String(fieldType).toLowerCase()
  
  if (type.includes('int') || type.includes('long') || type === 'integer') {
    return 'number'
  }
  if (type.includes('decimal') || type.includes('bigdecimal') || type.includes('double') || type.includes('float')) {
    return 'number'
  }
  if (type.includes('boolean') || type === 'bool') {
    return 'checkbox'
  }
  if (type.includes('date') && !type.includes('time')) {
    return 'date'
  }
  if (type.includes('datetime') || type.includes('timestamp') || (type.includes('date') && type.includes('time'))) {
    return 'datetime-local'
  }
  if (type.includes('time') && !type.includes('date')) {
    return 'time'
  }
  
  return 'text'
}

// Format VO field value for input
function formatVoFieldValueForInput(value, fieldType) {
  if (value === null || value === undefined) return ''
  
  const type = fieldType ? String(fieldType).toLowerCase() : ''
  
  // For number types
  if (type.includes('int') || type.includes('long') || type === 'integer' || 
      type.includes('decimal') || type.includes('bigdecimal') || type.includes('double') || type.includes('float')) {
    if (typeof value === 'number') return String(value)
    if (typeof value === 'string') {
      const num = parseFloat(value)
      if (!isNaN(num)) return String(num)
    }
    return String(value)
  }
  
  // For boolean
  if (type.includes('boolean') || type === 'bool') {
    if (typeof value === 'boolean') return value
    if (typeof value === 'string') {
      const lower = value.toLowerCase()
      return lower === 'true' || lower === '1'
    }
    return Boolean(value)
  }
  
  // For date/datetime
  if (type.includes('date') || type.includes('time')) {
    if (typeof value === 'string') {
      return value.replace(/^["']|["']$/g, '')
    }
    return String(value)
  }
  
  return String(value)
}

// Update VO field value
function updateVoFieldValue(fieldName, value) {
  if (!voEditorModal.value.fieldValues) {
    voEditorModal.value.fieldValues = {}
  }
  
  const field = (voEditorModal.value.prop?.voFields || []).find(f => f.name === fieldName)
  if (!field) return
  
  const fieldType = (field.type || 'String').toLowerCase()
  
  // Convert value based on type
  let convertedValue = value
  if (fieldType.includes('int') || fieldType.includes('long') || fieldType === 'integer') {
    convertedValue = value === '' ? 0 : parseInt(value, 10)
    if (isNaN(convertedValue)) convertedValue = 0
  } else if (fieldType.includes('decimal') || fieldType.includes('bigdecimal') || fieldType.includes('double') || fieldType.includes('float')) {
    convertedValue = value === '' ? 0.0 : parseFloat(value)
    if (isNaN(convertedValue)) convertedValue = 0.0
  } else if (fieldType.includes('boolean') || fieldType === 'bool') {
    convertedValue = typeof value === 'boolean' ? value : (value === true || value === 'true' || value === '1')
  }
  
  voEditorModal.value.fieldValues[fieldName] = convertedValue
}
</script>

<template>
  <div class="inspector-panel">
    <div class="inspector-panel__header">
      <div class="inspector-panel__title">
        <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
          <circle cx="12" cy="12" r="3"></circle>
          <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"></path>
        </svg>
        <span>Inspector</span>
        <span v-if="node" class="inspector-panel__subtitle">· {{ schema?.title || nodeLabel }} · {{ terminologyStore.ubiquitousLanguageMode ? (node.data?.displayName || node.data?.name || node.id) : (node.data?.name || node.id) }}</span>
      </div>
      <div class="inspector-panel__actions">
        <button class="inspector-panel__btn" @click="resetToNode" title="Reload" :disabled="saving">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
            <path d="M21 12a9 9 0 1 1-3-6.7"></path>
            <polyline points="21 3 21 9 15 9"></polyline>
          </svg>
        </button>
        <button
          class="inspector-panel__btn primary"
          @click="save"
          title="Save"
          :disabled="saving || !node || (!isDirty && !propIsDirty) || propHasBlockingErrors || !lockEditable"
        >
          <span v-if="saving">저장 중...</span>
          <span v-else>저장</span>
        </button>
      </div>
    </div>

    <!-- Selected nodes selector (when multiple nodes are selected) - separate section -->
    <div v-if="hasMultipleNodes && !props.nodeId && !props.nodeData" class="inspector-panel__node-selector-section">
      <select 
        class="inspector-panel__node-dropdown"
        :value="viewingNodeIndex"
        @change="viewingNodeIndex = parseInt($event.target.value)"
      >
        <option v-for="(selectedNode, index) in selectedNodes" :key="selectedNode.id" :value="index">
          {{ index + 1 }}. {{ terminologyStore.ubiquitousLanguageMode ? (selectedNode.data?.displayName || selectedNode.data?.name || selectedNode.name || selectedNode.id) : (selectedNode.data?.name || selectedNode.name || selectedNode.id) }} ({{ selectedNode.data?.type || selectedNode.type }})
        </option>
      </select>
    </div>

    <!-- 막기 전에 먼저 알린다. 아무 말 없이 저장만 실패하면 그 사이에 친
         글자가 사라진다.

         **`__body` 바깥에 둔다.** 그 안에는 open-pencil federated 편집기가
         들어 있어서, 형제 목록이 한 칸만 밀려도 Vue 의 패치가 죽은 서브트리로
         들어간다("Cannot set properties of null (setting '__vnode')"). 배너
         자신도 뿌리를 항상 그려서 노드 수를 고정한다. -->
    <LockBanner :holder="lockedByOther" :at-risk="lockAtRisk" />

    <div class="inspector-panel__body">
      <div v-if="!node" class="inspector-panel__empty">
        <div class="inspector-panel__empty-icon">
          <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" opacity="0.4">
            <circle cx="12" cy="12" r="3"></circle>
            <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1 0 2.83 2 2 0 0 1-2.83 0l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-2 2 2 2 0 0 1-2-2v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83 0 2 2 0 0 1 0-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1-2-2 2 2 0 0 1 2-2h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 0-2.83 2 2 0 0 1 2.83 0l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 2-2 2 2 0 0 1 2 2v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 0 2 2 0 0 1 0 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 2 2 2 2 0 0 1-2 2h-.09a1.65 1.65 0 0 0-1.51 1z"></path>
          </svg>
        </div>
        <div class="inspector-panel__empty-text">선택된 객체가 없습니다.</div>
        <div class="inspector-panel__empty-hint">캔버스에서 객체를 선택하세요</div>
      </div>
      <!-- 029 — ImplementationFile: source-code viewer (no tabs/forms) -->
      <div v-else-if="isImplementationFile" class="inspector-panel__content inspector-impl-file">
        <div class="inspector-impl-file__header">
          <div class="inspector-impl-file__parent">
            <span
              v-if="implementationFileParent.kind"
              class="inspector-impl-file__chip"
              :class="`inspector-impl-file__chip--${implementationFileParent.kind.toLowerCase()}`"
            >{{ implementationFileParent.kind }}</span>
            <span class="inspector-impl-file__parent-name">{{ implementationFileParent.name }}</span>
          </div>
          <div class="inspector-impl-file__path" :title="implementationFilePath">
            <span>{{ implementationFilePath }}</span>
            <span
              v-if="implementationFileParent.role && implementationFileParent.role !== 'primary'"
              class="inspector-impl-file__role"
            >{{ implementationFileParent.role }}</span>
          </div>
        </div>
        <div v-if="!claudeCodeWorkdir" class="inspector-impl-file__warning">
          워크스페이스가 열려있지 않습니다. Claude Code 탭에서 프로젝트를 먼저 여세요.
        </div>
        <div v-else class="inspector-impl-file__editor">
          <FileEditorPane :root="claudeCodeWorkdir" :path="implementationFilePath" />
        </div>
      </div>
      <div v-else class="inspector-panel__content">
        <div class="inspector-tabs">
          <button
            v-if="nodeLabel === 'UI'"
            class="inspector-tab"
            :class="{ active: activeTab === 'preview' }"
            @click="activeTab = 'preview'"
          >
            UI Preview
          </button>
          <button
            v-if="nodeLabel === 'UI'"
            class="inspector-tab"
            :class="{ active: activeTab === 'design' }"
            @click="activeTab = 'design'"
          >
            Design
          </button>
          <button
            class="inspector-tab"
            :class="{ active: activeTab === 'properties' }"
            @click="activeTab = 'properties'"
          >
            Properties
          </button>
          <button
            class="inspector-tab"
            :class="{ active: activeTab === 'traceability' }"
            @click="activeTab = 'traceability'"
          >
            출처
          </button>
          <!-- EM1 — ReadModel CQRS: 탭 버튼과 나란히 + 우측 정렬, 클릭 시 모달로 연산(Event→INSERT/UPDATE) 보기/편집.
               provisioning=CQRS 일 때만 (API/GraphQL/SharedDB 는 CQRS 연산이 아님). -->
          <button
            v-if="nodeLabel === 'ReadModel' && form.provisioningType === 'CQRS'"
            class="inspector-tab inspector-tab--cqrs"
            @click="showCqrsModal = true"
            title="CQRS — 이 ReadModel을 채우는 Event/연산"
          >
            CQRS
          </button>
        </div>

        <!-- 남이 잡고 있으면 **입력칸까지 막는다.**

             배너와 저장 버튼만 막아 두면 사람은 계속 칠 수 있고, 다 친 다음에야
             저장이 안 된다는 것을 안다 — 그 사이에 친 글자는 사라진다. 실제로
             그 상태로 나갔고 "비활성화가 안 된다"는 보고를 받았다.

             `fieldset[disabled]` 은 **안에 새로 생기는 칸까지** 함께 막는다.
             칸마다 `:disabled` 를 달면 새 칸을 더할 때 반드시 하나를 빠뜨린다.

             **탭 바는 밖에 둔다.** 안에 넣으면 읽기로 보는 사람이 다른 탭조차
             못 본다 — 잠금은 겹쳐 쓰는 것을 막는 것이지 사람을 막는 것이 아니다.

             껍데기는 잠김 여부와 무관하게 **늘 있다.** 이 자리는 open-pencil
             federated 편집기 옆이라, 형제가 생겼다 없어지면 Vue 의 패치가 죽은
             서브트리로 들어간다(파일 상단·LockBanner 에 같은 부류가 적혀 있다). -->
        <fieldset class="inspector-panel__lockguard" :disabled="!lockEditable">

        <div v-if="error" class="inspector-alert error">{{ error }}</div>
        <div v-else-if="successMsg" class="inspector-alert success">{{ successMsg }}</div>

        <div v-if="activeTab === 'preview' && nodeLabel === 'UI'" class="inspector-ui-preview">
          <div class="ui-preview-panel__header">
            <div class="ui-preview-panel__title">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <rect x="2" y="3" width="20" height="18" rx="2" />
                <line x1="2" y1="7" x2="22" y2="7" />
              </svg>
              <span>UI Preview</span>
            </div>
            <div class="ui-preview-panel__actions">
              <input
                ref="wireframeFileInputRef"
                type="file"
                accept="image/png,image/jpeg,image/jpg,image/webp"
                class="ui-preview-panel__file-input"
                @change="onWireframeFileSelected"
              />
              <button
                class="ui-preview-panel__btn"
                :disabled="wireframeUploading"
                title="Regenerate wireframe from screenshot"
                @click="triggerWireframeUpload"
              >
                <svg v-if="!wireframeUploading" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <rect x="3" y="3" width="18" height="18" rx="2" ry="2" />
                  <circle cx="8.5" cy="8.5" r="1.5" />
                  <polyline points="21 15 16 10 5 21" />
                </svg>
                <span v-else class="ui-preview-panel__btn-loading">...</span>
              </button>
              <!-- 컴포넌트 라이브러리(.fig)로 디자인(sceneGraph) 만들기 — Figma 계열. Figma 가 꺼진 서버(고객 서버)는
                   HTML 와이어프레임만 쓰므로 숨긴다(2026-11-24 현장 점검). -->
              <button
                v-if="FIGMA_VISIBLE"
                class="ui-preview-panel__btn"
                :disabled="componentGenLoading"
                :title="componentGenLoading ? 'Generating...' : 'Generate from component library (.fig)'"
                @click="generateComponentWireframe"
              >
                <svg v-if="componentGenLoading" width="16" height="16" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin">
                  <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
                </svg>
                <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <rect x="3" y="3" width="7" height="7" rx="1" />
                  <rect x="14" y="3" width="7" height="7" rx="1" />
                  <rect x="3" y="14" width="7" height="7" rx="1" />
                  <rect x="14" y="14" width="7" height="7" rx="1" />
                </svg>
              </button>
              <button class="ui-preview-panel__btn" @click="requestChat" title="Edit with AI">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path>
                </svg>
              </button>
              <!-- Only render when an HTML template exists. In figma /
                   figma-with-components modes the template is never
                   generated, so the disabled state was just visual noise. -->
              <button
                v-if="node.data?.template"
                class="ui-preview-panel__btn"
                :class="{ 'ui-preview-panel__btn--copied': templateCopied }"
                :title="templateCopied ? 'Copied!' : 'Copy wireframe code'"
                @click="copyTemplateCode"
              >
                <svg v-if="!templateCopied" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
                  <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
                </svg>
                <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <polyline points="20 6 9 17 4 12" />
                </svg>
              </button>
              <!-- Legacy template-based "Export to Figma" button removed
                   (duplicate icon with the sceneGraph clipboard button below;
                   the template flow predates the plugin path and is no longer
                   needed now that bidirectional sync runs through the
                   binding). -->
              <!-- Figma 로 옮기는 두 단추(클립보드 · .fig) — Figma 가 꺼진 서버에서는 없다 -->
              <button
                v-if="FIGMA_VISIBLE"
                class="ui-preview-panel__btn ui-preview-panel__btn--figma"
                :class="{ 'ui-preview-panel__btn--copied': figSceneCopied }"
                :disabled="!node.data?.sceneGraph || figSceneCopying"
                :title="figSceneCopied ? 'Copied! Paste in Figma (Ctrl+V)' : 'Copy design to Figma clipboard'"
                @click="copySceneGraphToFigma"
              >
                <svg v-if="figSceneCopying" width="16" height="16" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin">
                  <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
                </svg>
                <svg v-else-if="figSceneCopied" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#22c55e" stroke-width="2">
                  <polyline points="20 6 9 17 4 12" />
                </svg>
                <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M5 5.5A3.5 3.5 0 0 1 8.5 2H12v7H8.5A3.5 3.5 0 0 1 5 5.5z" />
                  <path d="M12 2h3.5a3.5 3.5 0 1 1 0 7H12V2z" />
                  <path d="M12 12.5a3.5 3.5 0 1 1 7 0 3.5 3.5 0 1 1-7 0z" />
                  <path d="M5 19.5A3.5 3.5 0 0 1 8.5 16H12v3.5a3.5 3.5 0 1 1-7 0z" />
                  <path d="M5 12.5A3.5 3.5 0 0 1 8.5 9H12v7H8.5A3.5 3.5 0 0 1 5 12.5z" />
                </svg>
              </button>
              <button
                v-if="FIGMA_VISIBLE"
                class="ui-preview-panel__btn"
                :disabled="!node.data?.sceneGraph || figFileExporting"
                :title="figFileExporting ? 'Exporting...' : 'Download as .fig file'"
                @click="exportAsFigFile"
              >
                <svg v-if="figFileExporting" width="16" height="16" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin">
                  <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
                </svg>
                <svg v-else width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                  <polyline points="7 10 12 15 17 10" />
                  <line x1="12" y1="15" x2="12" y2="3" />
                </svg>
              </button>
            </div>
          </div>

          <div v-if="wireframeUploadError" class="inspector-alert error">{{ wireframeUploadError }}</div>
          <div v-if="figmaError" class="inspector-alert error">{{ figmaError }}</div>
          <div v-if="figFileError" class="inspector-alert error">{{ figFileError }}</div>
          <div v-if="figSceneError" class="inspector-alert error">{{ figSceneError }}</div>
          <div v-if="figSceneCopied" class="inspector-alert success">Figma clipboard ready — Ctrl+V in Figma to paste.</div>
          <div v-if="componentGenError" class="inspector-alert error">{{ componentGenError }}</div>
          <div v-if="figmaPushStatus === 'pushing'" class="inspector-alert" style="background:#fef9c3;color:#854d0e;">
            <svg width="14" height="14" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin" style="display:inline-block;vertical-align:middle;margin-right:4px;">
              <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
            </svg>
            {{ figmaPushMessage }}
          </div>
          <div v-else-if="figmaPushStatus === 'success'" class="inspector-alert success">{{ figmaPushMessage }}</div>
          <div v-else-if="figmaPushStatus === 'saved'" class="inspector-alert success" style="background:#dcfce7;color:#166534;">{{ figmaPushMessage }}</div>
          <div v-else-if="figmaPushStatus === 'error'" class="inspector-alert error">{{ figmaPushMessage }}</div>
          <div v-if="figmaCopied" class="inspector-alert success">Figma clipboard ready — Ctrl+V in Figma to paste. If text is invisible, switch to another page and back.</div>

          <div class="ui-preview-panel__info">
            <div class="ui-preview-panel__name">{{ terminologyStore.ubiquitousLanguageMode ? (node.data?.displayName || node.data?.name) : node.data?.name }}</div>
            <div v-if="node.data?.attachedToName" class="ui-preview-panel__attached">
              <span class="label">Attached to:</span>
              <span class="value">{{ node.data?.attachedToName }}</span>
            </div>
            <div v-if="FIGMA_VISIBLE && node.data?.figmaNodeId" class="ui-preview-panel__attached" style="margin-top:4px;">
              <span class="label">Figma:</span>
              <span class="value" style="font-family:monospace;font-size:11px;">{{ node.data.figmaNodeId }}</span>
              <!-- Pull from Figma → reload Design with the current Figma frame
                   state. Routes through /api/figma-binding/pull-frame which
                   asks the plugin (no API token needed). -->
              <!-- 내보내기 — 가져오기와 같은 줄에 짝으로 둔다. 저장할 때
                   딸려 나가는 경로(onDesignSave)와 같은 엔드포인트다. -->
              <button
                class="ui-preview-panel__btn"
                style="margin-left:8px;width:24px;height:24px;"
                :disabled="figmaPushStatus === 'pushing'"
                :title="figmaPushStatus === 'pushing' ? '동기화 중...' : 'Figma로 내보내기'"
                @click="pushToFigmaFromInspector"
              >
                <svg v-if="figmaPushStatus === 'pushing'" width="12" height="12" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin">
                  <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
                </svg>
                <svg v-else width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <polyline points="17 8 12 3 7 8" /><line x1="12" y1="3" x2="12" y2="15" /><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                </svg>
              </button>
              <button
                class="ui-preview-panel__btn"
                style="margin-left:8px;width:24px;height:24px;"
                :disabled="figmaPushStatus === 'pushing'"
                :title="figmaPushStatus === 'pushing' ? 'Pulling...' : 'Figma에서 가져오기'"
                @click="pullFromFigmaToDesign"
              >
                <svg v-if="figmaPushStatus === 'pushing'" width="12" height="12" viewBox="0 0 24 24" class="ui-preview-panel__btn-spin">
                  <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2" stroke-dasharray="31.4 31.4" />
                </svg>
                <svg v-else width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <polyline points="7 10 12 15 17 10" /><line x1="12" y1="15" x2="12" y2="3" /><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                </svg>
              </button>
            </div>
            <div v-if="figmaSyncError" class="inspector-alert error" style="margin-top:4px;font-size:11px;">{{ figmaSyncError }}</div>
          </div>

          <div class="ui-preview-panel__content">
            <!-- Mode toggle: HTML | Figma (both always available)
                 Figma 가 꺼진 서버에서는 HTML 만 — 다만 이미 디자인(sceneGraph)으로 만들어진 화면은 그대로 볼 수 있게 남긴다 -->
            <div v-if="FIGMA_VISIBLE || hasRealSceneGraph" class="preview-mode-toggle">
              <button
                type="button"
                class="preview-mode-toggle__btn"
                :class="{ active: previewMode === 'figma' }"
                @click="previewMode = 'figma'"
              >Figma</button>
              <button
                type="button"
                class="preview-mode-toggle__btn"
                :class="{ active: previewMode === 'html' }"
                @click="previewMode = 'html'"
              >HTML</button>
            </div>

            <!-- ===================== FIGMA MODE ===================== -->
            <template v-if="previewMode === 'figma'">
              <!-- Read-only OpenPencil preview + inline AI edit chat -->
              <div v-if="hasRealSceneGraph && mainFrameId" class="ui-preview-figma">
                <div class="ui-preview-frame__browser-bar">
                  <div class="browser-dots">
                    <span></span><span></span><span></span>
                  </div>
                  <div class="browser-url">preview://{{ node.data?.name }}</div>
                  <button class="ui-preview-frame__open-editor" @click="openFullPageEditor" title="Open Full Editor">
                    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                      <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>
                      <polyline points="15 3 21 3 21 9"/>
                      <line x1="10" y1="14" x2="21" y2="3"/>
                    </svg>
                  </button>
                </div>
                <div class="ui-preview-figma__stage">
                  <Suspense>
                    <FramePreviewChat
                      :key="node?.id + '-fpc-' + mainFrameId"
                      :scene-data="sceneGraphData"
                      :frame-id="mainFrameId"
                      @save="onDesignSave"
                    />
                    <template #fallback>
                      <div class="ui-preview-frame__overlay">
                        <div class="ui-preview-frame__spinner" />
                        <div class="ui-preview-frame__overlay-text">Loading design engine...</div>
                      </div>
                    </template>
                  </Suspense>
                </div>
              </div>

              <!-- Converting: AI generating design from HTML wireframe -->
              <div v-else-if="convertingToDesign" class="inspector-design-ai-layout">
                <div class="inspector-design-ai-layout__status">
                  <div class="ui-preview-convert-panel__spinner" />
                  <span>OpenPencil AI로 디자인 변환 중...</span>
                  <button class="ui-preview-convert-panel__cancel" @click="cancelConvert">취소</button>
                </div>
                <div class="inspector-design-ai-layout__chat">
                  <Suspense>
                    <AIChatPanel
                      :initial-prompt="convertPrompt"
                      :on-update="onConvertUpdate"
                      :on-complete="onConvertComplete"
                    />
                    <template #fallback>
                      <div style="display:flex;align-items:center;justify-content:center;height:100px;color:#666;font-size:12px;">Loading AI...</div>
                    </template>
                  </Suspense>
                </div>
              </div>

              <!-- No Figma design yet -->
              <div v-else class="ui-preview-empty">
                <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1" opacity="0.3">
                  <rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>
                  <rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>
                </svg>
                <p>아직 Figma 디자인이 없습니다</p>
                <div v-if="FIGMA_VISIBLE" class="ui-preview-empty__gen-group">
                  <button
                    v-if="node.data?.template"
                    class="ui-preview-empty__btn"
                    @click="startConvertToDesign"
                  >HTML → Figma 변환</button>
                  <button
                    class="ui-preview-empty__btn"
                    :disabled="componentGenLoading"
                    @click="generateComponentWireframe"
                  >{{ componentGenLoading ? '생성 중...' : 'Component로 생성' }}</button>
                </div>
              </div>
            </template>

            <!-- ===================== HTML MODE ===================== -->
            <template v-else>
              <!-- Read-only HTML wireframe — 수정 챗은 틀 밖(아래)에 따로 둔다(2026-11-24) -->
              <template v-if="node.data?.template">
              <div class="ui-preview-html">
                <div class="ui-preview-frame__browser-bar">
                  <div class="browser-dots">
                    <span></span><span></span><span></span>
                  </div>
                  <div class="browser-url">preview://{{ node.data?.name }}</div>
                </div>
                <div class="ui-preview-html__render">
                  <div v-if="htmlEditing || wireframeUploading" class="ui-preview-frame__overlay" aria-live="polite">
                    <div class="ui-preview-frame__spinner" />
                    <div class="ui-preview-frame__overlay-text">재생성 중…</div>
                  </div>
                  <div v-html="node.data?.template"></div>
                </div>
              </div>
              <!-- AI 로 화면 수정 — 와이어프레임 틀 안에 붙어 있으면 화면의 입력 칸처럼 보였다(2026-11-24 현장 지적).
                   틀 밖에 제목 · 안내와 함께 둔다. 보내면 이 UI 의 HTML 이 바뀐다(되돌리기 없음). -->
              <section class="ai-edit" aria-label="AI 로 화면 수정">
                <div class="ai-edit__head">
                  <span class="ai-edit__title">✨ AI 로 화면 수정</span>
                  <span class="ai-edit__hint">보내면 이 화면의 HTML 이 바뀝니다</span>
                </div>
                <div class="preview-chat-bar">
                  <input
                    v-model="htmlChatInput"
                    type="text"
                    class="preview-chat-bar__input"
                    placeholder="예: 검색 조건에 기간을 추가해 줘 · 저장 버튼을 오른쪽 위로"
                    :disabled="htmlEditing"
                    @keyup.enter="sendHtmlEdit"
                  />
                  <button
                    type="button"
                    class="preview-chat-bar__send"
                    :disabled="htmlEditing || !htmlChatInput.trim()"
                    @click="sendHtmlEdit"
                  >{{ htmlEditing ? '수정 중…' : '수정' }}</button>
                </div>
                <div v-if="htmlEditError" class="inspector-alert error">{{ htmlEditError }}</div>
              </section>
              </template>

              <!-- No HTML template yet -->
              <div v-else class="ui-preview-empty">
                <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1" opacity="0.3">
                  <rect x="2" y="3" width="20" height="18" rx="2" />
                  <line x1="2" y1="7" x2="22" y2="7" />
                  <rect x="4" y="9" width="7" height="3" rx="0.5" stroke-dasharray="2 1" />
                  <rect x="4" y="14" width="16" height="2" rx="0.5" stroke-dasharray="2 1" />
                </svg>
                <p>아직 HTML 와이어프레임이 없습니다</p>
                <div class="ui-preview-empty__gen-group">
                  <button
                    class="ui-preview-empty__btn"
                    :disabled="htmlEditing"
                    @click="generateHtmlFromPrompt"
                  >{{ htmlEditing ? '생성 중...' : 'AI로 HTML 생성' }}</button>
                </div>
                <div v-if="htmlEditError" class="inspector-alert error" style="margin-top:8px;">{{ htmlEditError }}</div>
              </div>
            </template>
          </div>
        </div>

        <!-- Design tab: OpenPencil FrameEditor (synchronous mount; see import note above) -->
        <div v-if="activeTab === 'design' && nodeLabel === 'UI'" class="inspector-design-editor">
          <div v-if="hasRealSceneGraph && mainFrameId && frameEditorVisible" class="inspector-design-editor__content">
            <FrameEditor
              :key="node?.id + '-' + mainFrameId + '-' + designEditorKey"
              :scene-data="sceneGraphData"
              :frame-id="mainFrameId"
              :on-save="onDesignSave"
              :on-pull="hasFigmaConnection ? pullFromFigmaToDesign : undefined"
            />
          </div>
          <div v-else-if="hasRealSceneGraph && mainFrameId && !frameEditorVisible" class="inspector-design-editor__loading">
            Loading design editor...
          </div>
          <div v-else class="inspector-design-editor__empty">
            <div v-if="convertingToDesign" class="inspector-design-ai-layout">
              <div class="inspector-design-ai-layout__status">
                <div class="ui-preview-convert-panel__spinner" />
                <span>AI로 디자인 생성 중...</span>
                <button class="ui-preview-convert-panel__cancel" @click="cancelConvert">취소</button>
              </div>
              <div class="inspector-design-ai-layout__chat">
                <Suspense>
                  <AIChatPanel
                    :initial-prompt="convertPrompt"
                    :on-update="onConvertUpdate"
                    :on-complete="onConvertComplete"
                  />
                  <template #fallback>
                    <div style="display:flex;align-items:center;justify-content:center;height:100px;color:#666;font-size:12px;">Loading AI...</div>
                  </template>
                </Suspense>
              </div>
            </div>
            <div v-else class="inspector-design-editor__generating" style="display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;height:100%;color:#888;font-size:13px;">
              <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1" opacity="0.3">
                <rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/>
                <rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>
              </svg>
              <p style="margin:0;">디자인이 없습니다</p>
              <div v-if="FIGMA_VISIBLE" style="display:flex;gap:8px;flex-wrap:wrap;justify-content:center;">
                <button
                  class="ui-preview-empty__btn"
                  :disabled="componentGenLoading"
                  @click="generateComponentWireframe"
                  style="font-size:12px;"
                >
                  {{ componentGenLoading ? '생성 중...' : 'Component로 생성' }}
                </button>
                <button
                  class="ui-preview-empty__btn"
                  @click="startConvertToDesign"
                  style="font-size:12px;background:#333;"
                >
                  OpenPencil AI로 생성
                </button>
                <button
                  class="ui-preview-empty__btn"
                  :disabled="backendGenLoading"
                  @click="generateBackendWireframe"
                  style="font-size:12px;background:#0acf83;color:#fff;"
                  title="백엔드 LLM이 와이어프레임을 직접 생성하고 그래프에 저장합니다 (브라우저 작업 없음)"
                >
                  {{ backendGenLoading ? backendGenProgress || '생성 중…' : '백엔드 AI로 생성' }}
                </button>
              </div>
              <div v-if="backendGenLoading || backendGenError" style="margin-top:8px;font-size:11px;color:#888;max-width:320px;text-align:center;">
                {{ backendGenProgress || backendGenError }}
              </div>
            </div>
          </div>
        </div>

        <!-- AI Chat panel (OpenPencil mode) -->
        <div v-if="showAIChatPanel && wireframeGenMode === 'open-pencil-ai'" class="inspector-ai-chat-panel">
          <div class="inspector-ai-chat-panel__header">
            <span>OpenPencil AI</span>
            <button class="inspector-ai-chat-panel__close" @click="showAIChatPanel = false">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
              </svg>
            </button>
          </div>
          <div class="inspector-ai-chat-panel__body">
            <Suspense>
              <AIChatPanel
                :scene-data="sceneGraphData"
                :on-update="onAIChatUpdate"
              />
              <template #fallback>
                <div style="display:flex;align-items:center;justify-content:center;height:200px;color:#888;font-size:12px;">
                  Loading AI chat...
                </div>
              </template>
            </Suspense>
          </div>
        </div>

        <!-- Full Page Editor modal overlay -->
        <Teleport to="body">
          <div v-if="showFullPageEditor" class="full-page-editor-overlay">
            <div class="full-page-editor-overlay__header">
              <span>Page Editor - {{ node?.data?.name }}</span>
              <button class="full-page-editor-overlay__close" @click="closeFullPageEditor">
                <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/>
                </svg>
              </button>
            </div>
            <div class="full-page-editor-overlay__body">
              <Suspense>
                <FullPageEditor
                  :scene-data="sceneGraphData"
                  :on-save="onFullPageSave"
                />
                <template #fallback>
                  <div style="display:flex;align-items:center;justify-content:center;height:100%;color:#888;">
                    Loading full editor...
                  </div>
                </template>
              </Suspense>
            </div>
          </div>
        </Teleport>

        <div v-if="activeTab === 'properties'" class="inspector-form">
          <div class="inspector-kv">
            <div class="k">id</div>
            <div class="v">{{ node.id }}</div>
          </div>
          <div class="inspector-kv">
            <div class="k">type</div>
            <div class="v">{{ nodeLabel }}</div>
          </div>

          <!-- Invariant branch (027 — aggregate-invariants). -->
          <div v-if="showInvariantEditor" class="inspector-invariant-section">
            <InvariantEditor :invariant-id="node.id" @deleted="$emit('close')" />
          </div>

          <!-- UserStory branch (spec 019-userstory-properties-panel). -->
          <div v-if="showUserStoryEditor" class="inspector-userstory-section">
            <div class="inspector-field">
              <label class="inspector-field__label">As a (role)</label>
              <input
                class="inspector-input"
                type="text"
                v-model="userStoryForm.role"
                :disabled="userStorySaving"
                placeholder="user, customer, admin..."
              />
            </div>
            <div class="inspector-field">
              <label class="inspector-field__label">I want to (action)</label>
              <textarea
                class="inspector-textarea"
                v-model="userStoryForm.action"
                :disabled="userStorySaving"
                rows="3"
                placeholder="perform some action..."
              />
            </div>
            <div class="inspector-field">
              <label class="inspector-field__label">So that (benefit)</label>
              <textarea
                class="inspector-textarea"
                v-model="userStoryForm.benefit"
                :disabled="userStorySaving"
                rows="2"
                placeholder="I can achieve some benefit..."
              />
            </div>
            <div class="inspector-field">
              <label class="inspector-field__label">Priority</label>
              <select class="inspector-select" v-model="userStoryForm.priority" :disabled="userStorySaving">
                <option v-for="opt in USER_STORY_PRIORITY_OPTIONS" :key="opt" :value="opt">{{ opt }}</option>
              </select>
            </div>
            <div class="inspector-field">
              <label class="inspector-field__label">Status</label>
              <select class="inspector-select" v-model="userStoryForm.status" :disabled="userStorySaving">
                <option v-for="opt in USER_STORY_STATUS_OPTIONS" :key="opt" :value="opt">{{ opt }}</option>
              </select>
            </div>

            <!-- Acceptance Criteria editor -->
            <div class="inspector-userstory-criteria">
              <div class="inspector-section__header">
                <h3 class="inspector-section__title">
                  Acceptance Criteria
                  <span v-if="userStoryForm.criteriaUserEdited" class="inspector-userstory-criteria__edited-badge" title="이 Acceptance Criteria는 수동 편집되었으며 재생성으로 덮어쓰지 않습니다.">edited</span>
                </h3>
              </div>
              <div v-if="userStoryForm.acceptanceCriteria.length === 0" class="inspector-userstory-criteria__empty">
                아직 작성된 Acceptance Criteria가 없습니다.
              </div>
              <div
                v-for="(_, idx) in userStoryForm.acceptanceCriteria"
                :key="idx"
                class="inspector-userstory-criteria__row"
              >
                <span class="inspector-userstory-criteria__index">{{ idx + 1 }}.</span>
                <textarea
                  class="inspector-textarea inspector-userstory-criteria__input"
                  v-model="userStoryForm.acceptanceCriteria[idx]"
                  :disabled="userStorySaving"
                  rows="2"
                  placeholder="Given/When/Then 작성 시 참고할 조건을 입력하세요"
                />
                <div class="inspector-userstory-criteria__row-actions">
                  <button
                    type="button"
                    class="inspector-userstory-criteria__btn"
                    :disabled="userStorySaving || idx === 0"
                    @click="moveCriterionUp(idx)"
                    title="위로"
                  >▲</button>
                  <button
                    type="button"
                    class="inspector-userstory-criteria__btn"
                    :disabled="userStorySaving || idx === userStoryForm.acceptanceCriteria.length - 1"
                    @click="moveCriterionDown(idx)"
                    title="아래로"
                  >▼</button>
                  <button
                    type="button"
                    class="inspector-userstory-criteria__btn inspector-userstory-criteria__btn--danger"
                    :disabled="userStorySaving"
                    @click="removeAcceptanceCriterion(idx)"
                    title="삭제"
                  >✕</button>
                </div>
              </div>
              <button
                type="button"
                class="inspector-userstory-criteria__add"
                :disabled="userStorySaving || userStoryForm.acceptanceCriteria.length >= MAX_ACCEPTANCE_CRITERIA"
                @click="addAcceptanceCriterion"
              >
                + Acceptance Criterion 추가
              </button>
            </div>

            <div class="inspector-userstory-actions">
              <button
                type="button"
                class="inspector-panel__btn primary"
                :disabled="userStorySaving || !userStoryDirty"
                @click="saveUserStory"
              >
                <span v-if="userStorySaving">저장 중...</span>
                <span v-else>저장</span>
              </button>
            </div>
            <div v-if="userStoryError" class="inspector-userstory-message inspector-userstory-message--error">{{ userStoryError }}</div>
            <div v-if="userStorySuccess" class="inspector-userstory-message inspector-userstory-message--success">{{ userStorySuccess }}</div>
          </div>

          <div v-for="field in (schema?.fields || [])" :key="field.key" class="inspector-field">
            <label class="inspector-field__label">
              {{ field.label }}
              <span v-if="dirtyFields.includes(field.key)" class="inspector-field__dirty">•</span>
            </label>

            <input
              v-if="field.input === 'text'"
              class="inspector-input"
              type="text"
              :placeholder="field.placeholder"
              v-model="form[field.key]"
              :disabled="saving"
            />

            <textarea
              v-else-if="field.input === 'textarea'"
            class="inspector-textarea"
            :class="{ 'inspector-textarea--template': field.key === 'template' }"
              :placeholder="field.placeholder"
              v-model="form[field.key]"
              :disabled="saving"
            :rows="field.key === 'template' ? 16 : 5"
            />

            <select
              v-else-if="field.input === 'select'"
              class="inspector-select"
              v-model="form[field.key]"
              :disabled="saving"
            >
              <option v-for="opt in (field.options || ProvisioningTypeOptions)" :key="opt" :value="opt">
                {{ opt }}
              </option>
            </select>

            <div v-if="field.helpText" class="inspector-field__help">{{ field.helpText }}</div>
          </div>

          <PropertyEditorTable
            v-if="showPropertyEditor"
            ref="propertyEditorRef"
            :node="node"
            :disabled="saving"
            @state-change="onPropertyEditorStateChange"
          />

          <!-- Aggregate drill-down: open the Aggregate tab focused on this aggregate -->
          <div v-if="isAggregateNode" class="inspector-aggregate-detail">
            <button class="inspector-aggregate-detail__btn" @click="openAggregateDetail">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <rect x="3" y="3" width="7" height="7"></rect>
                <rect x="14" y="3" width="7" height="7"></rect>
                <rect x="14" y="14" width="7" height="7"></rect>
                <rect x="3" y="14" width="7" height="7"></rect>
              </svg>
              <span>어그리거트 디테일 보기</span>
            </button>
          </div>

          <!-- GWT Editor Section -->
          <div v-if="showGWTEditor" class="inspector-gwt-section">
            <div class="inspector-section__header">
              <h3 class="inspector-section__title">Given / When / Then</h3>
            </div>

            <!-- GWT Mapped Objects Display (Read-only) -->
            <div v-if="form.gwtSets && form.gwtSets.length > 0" class="inspector-gwt-mapped-objects">
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">Given:</span>
                <span class="gwt-preview-value">{{ form.gwtSets[0]?.given?.name || 'Not set' }}</span>
              </div>
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">When:</span>
                <span class="gwt-preview-value">{{ form.gwtSets[0]?.when?.name || 'Not set' }}</span>
              </div>
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">Then:</span>
                <span class="gwt-preview-value">{{ form.gwtSets[0]?.then?.name || 'Not set' }}</span>
              </div>
              <div v-if="form.gwtSets.length > 1" class="gwt-test-cases-count">
                <span class="gwt-test-cases-count-text">{{ form.gwtSets.length }} test cases</span>
              </div>
              <div class="gwt-preview-actions">
                <button
                  class="inspector-section__btn"
                  @click="openGWTDetailModal()"
                  :disabled="saving"
                  title="Edit GWT Details"
                >
                  Detail
                </button>
              </div>
            </div>
            
            <!-- Policy Mapped Objects from Relationships (when GWT not yet generated) -->
            <div v-else-if="nodeLabel === 'Policy'" class="inspector-gwt-mapped-objects">
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">Given:</span>
                <span class="gwt-preview-value">{{ getPolicyMappedGiven() || 'Not set' }}</span>
              </div>
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">When:</span>
                <span class="gwt-preview-value">{{ getPolicyMappedWhen() || 'Not set' }}</span>
              </div>
              <div class="gwt-preview-item">
                <span class="gwt-preview-label">Then:</span>
                <span class="gwt-preview-value">{{ getPolicyMappedThen() || 'Not set' }}</span>
              </div>
              <div class="gwt-preview-actions">
                <button
                  class="inspector-section__btn"
                  @click="openGWTDetailModal()"
                  :disabled="saving"
                  title="Open GWT Detail Modal"
                >
                  Detail
                </button>
              </div>
            </div>
            
            <!-- Empty State (for Command) -->
            <div v-else class="inspector-gwt-empty">
              <div class="gwt-empty-message">No GWT test cases defined</div>
              <button
                class="inspector-section__btn"
                @click="openGWTDetailModal()"
                :disabled="saving"
                title="Open GWT Detail Modal"
              >
                Detail
              </button>
            </div>

            <!-- Full GWT Editor (hidden, will be moved to modal) -->
            <div v-if="false && (form.given || form.when || form.then)" class="inspector-gwt-editor">
              <!-- Given -->
              <div class="gwt-field">
                <label class="gwt-field__label">
                  Given
                  <span v-if="dirtyFields.includes('given')" class="inspector-field__dirty">•</span>
                </label>
                <input
                  class="inspector-input"
                  type="text"
                  placeholder="e.g., Command: CancelOrder or Event: OrderCancelled"
                  v-model="form.given.name"
                  :disabled="saving"
                />
                <textarea
                  class="inspector-textarea"
                  rows="2"
                  placeholder="Given description (optional)"
                  v-model="form.given.description"
                  :disabled="saving"
                />
                <!-- Field Values -->
                <div v-if="form.given" class="gwt-field-values">
                  <label class="gwt-field-values__label">Field Values</label>
                  <div v-for="(value, key) in form.given.fieldValues" :key="key" class="gwt-field-value-row">
                    <input
                      class="inspector-input gwt-field-value-key"
                      type="text"
                      :value="key"
                      @input="form.given.fieldValues[$event.target.value] = form.given.fieldValues[key]; if ($event.target.value !== key) delete form.given.fieldValues[key]"
                      placeholder="Property name"
                      :disabled="saving"
                    />
                    <span class="gwt-field-value-separator">:</span>
                    <input
                      class="inspector-input gwt-field-value-value"
                      type="text"
                      v-model="form.given.fieldValues[key]"
                      placeholder="Test value"
                      :disabled="saving"
                    />
                    <button
                      class="gwt-field-value-remove"
                      @click="removeFieldValue('given', key)"
                      :disabled="saving"
                      title="Remove field"
                    >
                      ×
                    </button>
                  </div>
                  <button
                    class="gwt-field-value-add"
                    @click="addFieldValue('given')"
                    :disabled="saving"
                    title="Add field value"
                  >
                    + Add Field Value
                  </button>
                </div>
                <div class="gwt-field__actions">
                  <button
                    class="gwt-field__btn"
                    @click="removeGWT('given')"
                    :disabled="saving"
                    title="Remove Given"
                  >
                    Remove
                  </button>
                </div>
              </div>

              <!-- When -->
              <div class="gwt-field">
                <label class="gwt-field__label">
                  When
                  <span v-if="dirtyFields.includes('when')" class="inspector-field__dirty">•</span>
                </label>
                <input
                  class="inspector-input"
                  type="text"
                  placeholder="e.g., Aggregate: Order"
                  v-model="form.when.name"
                  :disabled="saving"
                />
                <textarea
                  class="inspector-textarea"
                  rows="2"
                  placeholder="When description (optional)"
                  v-model="form.when.description"
                  :disabled="saving"
                />
                <!-- Field Values -->
                <div v-if="form.when" class="gwt-field-values">
                  <label class="gwt-field-values__label">Field Values</label>
                  <div v-for="(value, key) in form.when.fieldValues" :key="key" class="gwt-field-value-row">
                    <input
                      class="inspector-input gwt-field-value-key"
                      type="text"
                      :value="key"
                      @input="form.when.fieldValues[$event.target.value] = form.when.fieldValues[key]; if ($event.target.value !== key) delete form.when.fieldValues[key]"
                      placeholder="Property name"
                      :disabled="saving"
                    />
                    <span class="gwt-field-value-separator">:</span>
                    <input
                      class="inspector-input gwt-field-value-value"
                      type="text"
                      v-model="form.when.fieldValues[key]"
                      placeholder="Test value"
                      :disabled="saving"
                    />
                    <button
                      class="gwt-field-value-remove"
                      @click="removeFieldValue('when', key)"
                      :disabled="saving"
                      title="Remove field"
                    >
                      ×
                    </button>
                  </div>
                  <button
                    class="gwt-field-value-add"
                    @click="addFieldValue('when')"
                    :disabled="saving"
                    title="Add field value"
                  >
                    + Add Field Value
                  </button>
                </div>
                <div class="gwt-field__actions">
                  <button
                    class="gwt-field__btn"
                    @click="removeGWT('when')"
                    :disabled="saving"
                    title="Remove When"
                  >
                    Remove
                  </button>
                </div>
              </div>

              <!-- Then -->
              <div class="gwt-field">
                <label class="gwt-field__label">
                  Then
                  <span v-if="dirtyFields.includes('then')" class="inspector-field__dirty">•</span>
                </label>
                <input
                  class="inspector-input"
                  type="text"
                  placeholder="e.g., Event: OrderCancelled"
                  v-model="form.then.name"
                  :disabled="saving"
                />
                <textarea
                  class="inspector-textarea"
                  rows="2"
                  placeholder="Then description (optional)"
                  v-model="form.then.description"
                  :disabled="saving"
                />
                <!-- Field Values -->
                <div v-if="form.then" class="gwt-field-values">
                  <label class="gwt-field-values__label">Field Values</label>
                  <div v-for="(value, key) in form.then.fieldValues" :key="key" class="gwt-field-value-row">
                    <input
                      class="inspector-input gwt-field-value-key"
                      type="text"
                      :value="key"
                      @input="form.then.fieldValues[$event.target.value] = form.then.fieldValues[key]; if ($event.target.value !== key) delete form.then.fieldValues[key]"
                      placeholder="Property name"
                      :disabled="saving"
                    />
                    <span class="gwt-field-value-separator">:</span>
                    <input
                      class="inspector-input gwt-field-value-value"
                      type="text"
                      v-model="form.then.fieldValues[key]"
                      placeholder="Test value"
                      :disabled="saving"
                    />
                    <button
                      class="gwt-field-value-remove"
                      @click="removeFieldValue('then', key)"
                      :disabled="saving"
                      title="Remove field"
                    >
                      ×
                    </button>
                  </div>
                  <button
                    class="gwt-field-value-add"
                    @click="addFieldValue('then')"
                    :disabled="saving"
                    title="Add field value"
                  >
                    + Add Field Value
                  </button>
                </div>
                <div class="gwt-field__actions">
                  <button
                    class="gwt-field__btn"
                    @click="removeGWT('then')"
                    :disabled="saving"
                    title="Remove Then"
                  >
                    Remove
                  </button>
                </div>
              </div>
            </div>
          </div>

        </div>

        <!-- Traceability Tab — Source-of-truth view (verification §3.8) -->
        <div v-if="activeTab === 'traceability'" class="inspector-traceability">
          <div v-if="traceLoading" class="trace-loading">
            <span class="spinner"></span> 출처 조회 중...
          </div>
          <div v-else-if="traceError" class="trace-empty">
            {{ traceError }}
          </div>
          <div v-else-if="traceData" class="trace-content">

            <!-- Header: which node + BC context (BC is NOT source — just orientation) -->
            <div v-if="traceData.node" class="trace-node-header">
              <span class="trace-step__badge"
                :class="`trace-step__badge--${(traceData.node.type || '').toLowerCase()}`">
                {{ traceData.node.type }}
              </span>
              <span class="trace-node-header__name">{{ traceData.node.name }}</span>
              <span v-if="traceData.bc" class="trace-node-header__bc">in BC: {{ traceData.bc.name }}</span>
            </div>

            <!-- Primary source emphasis — type-specific (Aggregate → Root Table,
                 Command/Event → Acceptance GWT). The detailed BL rules + functions
                 are still listed below; this just surfaces what most defines the
                 node's grounding for quick scanning. -->
            <div v-if="primaryRootTables.length" class="trace-primary trace-primary--table">
              <div class="trace-primary__title">
                <span class="trace-primary__icon">📊</span>
                Root Tables — Aggregate 가 영속되는 DB 테이블
              </div>
              <!--
                ⚠ 배지 뜻을 **눈에 보이게** 적는다 (2026-10-22).
                전에는 `title` 로만 달아 뒀는데, 기본 툴팁은 1초쯤 머물러야 떠서
                "올려도 안 뜬다" 는 말을 들었다. 읽는 사람이 배지 뜻을 모르면
                **직접과 간접을 가른 것이 아무 의미가 없다.**

                ⚠ 글을 **설계자 말로** 다시 썼다 (2026-10-23). 전에는
                "출처 루틴이 직접 하지 않고, 그 루틴이 부르는 쪽이 한다" 였는데
                세 가지가 문제였다 —
                  ① `루틴`·`부르는 쪽` 은 **개발자 말**이다. 이 화면을 읽는
                     설계자는 그 말을 모른다
                  ② **방법**만 설명하고 **뜻**을 안 적었다. 읽는 사람이 내릴
                     판단은 "이 테이블이 정말 이 Aggregate 것인가" 인데 그 답이
                     없었다
                  ③ **배지가 없을 때**를 아무 데서도 안 적었다. `READS(없음) ·
                     WRITES(간접)` 을 보면 없는 쪽이 무슨 뜻인지 알 길이 없다
                그리고 `표` 와 `테이블` 을 섞어 쓰고 있었다 — 바로 위 제목이
                "DB 테이블" 인데 여기만 "표" 였다. 설계자가 **화면의 표(그리드)**
                로 읽을 수 있는 자리다.
              -->
              <div class="trace-legend">
                <span class="trace-legend__item">
                  <span class="trace-primary-table__access trace-primary-table__access--reads">READS</span>
                  이 테이블에서 값을 가져온다
                </span>
                <span class="trace-legend__item">
                  <span class="trace-primary-table__access trace-primary-table__access--writes">WRITES</span>
                  이 테이블의 값을 바꾼다 (저장·수정·삭제)
                </span>
<!--
                  ⚠ **측정이 말할 수 있는 데까지만 말한다** (2026-10-26 · ISS-63).
                  전에는 "이 테이블은 이 Aggregate 의 것으로 볼 만하다" ·
                  "주인은 다른 Aggregate 일 수 있다 · 경계를 다시 볼 자리다" 라고
                  **주인 이야기**를 했다. 그런데 배지가 재는 것은 주인이 아니라
                  **"한 다리 건넜나"** 다 — 직접은 그 기능 안의 SQL, 간접은 그
                  기능이 부르는 것의 SQL(CALLS 한 홉).

                  이 코드베이스는 **SQL 이 DAO 에, 규칙이 Service 에** 있어서
                  출처가 Service 면 **구조상 전부 간접**이다. 경계가 흐려서가
                  아니라 그 다리를 타야 테이블이 보이기 때문이다(안 타던 때는
                  Aggregate 테이블이 0개였다). 그걸 "경계를 다시 볼 자리" 라고
                  하면 **계층 구조를 경계 문제로 오해하게** 만든다.

                  판단의 **재료**는 주되, 판단을 **대신 내리지 않는다.**
                -->
                <span class="trace-legend__item">
                  <span class="trace-legend__none">배지 없음</span>
                  이 기능이 <b>자기 안에서</b> 직접 다룬다
                </span>
                <span class="trace-legend__item">
                  <span class="trace-table__via">간접</span>
                  이 기능이 <b>부르는 다른 기능</b>이 다룬다 (한 다리 건넌다)
                </span>
                <span class="trace-legend__note">
                  ⓘ 둘은 <b>닿는 방법</b>의 차이입니다 — 테이블의 <b>주인</b>을 말하지 않습니다.
                  저장 코드를 따로 두는 구조에서는 <b>간접이 많은 것이 정상</b>입니다.
                </span>
              </div>
              <div v-for="tbl in primaryRootTables" :key="tbl.name" class="trace-primary-table">
                <div class="trace-primary-table__header">
                  <span class="trace-primary-table__name">{{ tbl.name }}</span>
                  <!--
                    ⚠ 배지를 **접근 종류 옆에** 붙인다 (2026-10-22). 표 단위로
                    달면 `READS 직접 + WRITES 경유` 인 표가 통째로 직접이 되어
                    **경유인 쓰기가 직접인 척**한다 — 실측에서 걸린 자리다.
                  -->
                  <span v-for="a in tbl.accesses" :key="a.op" class="trace-access">
                    <span class="trace-primary-table__access"
                      :class="`trace-primary-table__access--${a.op.toLowerCase()}`">{{ a.op }}</span>
                    <!-- ⚠ 값(`call`)은 그대로 두고 **보이는 글자만** 바꾼다 —
                         `간접` 이 `직접` 과 짝이 맞고 배지에 들어가는 길이다. -->
                    <span v-if="a.via === 'call'" class="trace-table__via"
                      :title="`이 기능이 자기 안에서 ${a.op === 'READS' ? '읽지' : '쓰지'} 않고, 부르는 다른 기능이 한다 (한 다리 건넌다)`">
                      간접
                    </span>
                  </span>
                  <span v-if="tbl.columns.length" class="trace-primary-table__count">{{ tbl.columns.length }} cols</span>
                </div>
                <div v-if="tbl.columns.length" class="trace-primary-table__cols">
                  <span v-for="col in tbl.columns" :key="col.name" class="trace-primary-table__col">
                    <strong v-if="col.pk">🔑</strong>
                    {{ col.name }}<span class="trace-primary-table__col-type">: {{ col.type }}</span>
                  </span>
                </div>
              </div>
            </div>

            <div v-if="primaryAcceptanceTests.length" class="trace-primary trace-primary--gwt">
              <div class="trace-primary__title">
                <span class="trace-primary__icon">🎯</span>
                Acceptance Test
                <span class="trace-primary__hint">— Rule.statement (헤더) 이 의미적 condition, Given/When/Then 은 분석기 Example raw</span>
              </div>
              <div v-for="(at, idx) in primaryAcceptanceTests" :key="`${at.usId}-${idx}`" class="trace-primary-gwt">
                <div class="trace-primary-gwt__header">
                  <span class="trace-step__badge trace-step__badge--us">{{ at.usId }}</span>
                  <span v-if="at.ruleSeq" class="trace-primary-gwt__seq">{{ at.ruleSeq }}</span>
                  <span class="trace-primary-gwt__title">{{ at.ruleTitle }}</span>
                </div>
                <div class="trace-primary-gwt__body">
                  <div v-if="at.given" class="trace-primary-gwt__row">
                    <span class="trace-primary-gwt__label">Given</span>
                    <span class="trace-primary-gwt__text">{{ at.given }}</span>
                  </div>
                  <div v-if="at.when" class="trace-primary-gwt__row">
                    <span class="trace-primary-gwt__label">When</span>
                    <span class="trace-primary-gwt__text">{{ at.when }}</span>
                  </div>
                  <div v-if="at.then" class="trace-primary-gwt__row">
                    <span class="trace-primary-gwt__label">Then</span>
                    <span class="trace-primary-gwt__text">{{ at.then }}</span>
                  </div>
                </div>
              </div>
            </div>

            <template v-if="allSources.length">
              <div class="trace-sources">
                <div class="trace-sources__caption">
                  이 노드는 <strong>{{ allSources.length }}개 User Story</strong> 위에서 만들어졌습니다
                  <!-- <span v-if="groundedCount < allSources.length">
                    (BL 매핑 보유 {{ groundedCount }}개 / 미매핑 {{ allSources.length - groundedCount }}개)
                  </span> -->
                </div>

                <div v-for="(src, sIdx) in allSources" :key="src.us.id" class="trace-source"
                  :class="{ 'trace-source--ungrounded': !(src.rules || []).length }">
                  <!-- US header -->
                  <button class="trace-source__header" @click="toggleBL(`src-${sIdx}`)">
                    <span class="trace-source__toggle">{{ expandedBLs.has(`src-${sIdx}`) ? '▼' : '▶' }}</span>
                    <span class="trace-step__badge trace-step__badge--us">US</span>
                    <span class="trace-source__usid">{{ src.us.id }}</span>
                    <span class="trace-source__action">
                      <span v-if="src.us.role" class="trace-source__role">as a {{ src.us.role }},</span>
                      {{ src.us.action }}
                    </span>
                    <span class="trace-source__rule-count"
                      :class="{ 'trace-source__rule-count--zero': !(src.rules || []).length }">
                      {{ (src.rules || []).length }} BL
                    </span>
                  </button>

                  <div v-if="expandedBLs.has(`src-${sIdx}`)" class="trace-source__body">
                    <!-- BL not mapped — show simple note. The US itself was derived
                         from the BPM Task description only (no Rule/Example chain). -->
                    <div v-if="!(src.rules || []).length" class="trace-source__empty">
                      📄 매핑된 BL 없음 — BPM Task 자연어 설명만 source
                    </div>

                    <!-- Source rules: Rule.statement + Example given/when/then -->
<!--
                      주 근거와 보조 근거를 구분한다. 굵은 레거시 룰 하나가 여러
                      task 를 정당하게 뒷받침한다 — 메서드 하나가 검증·저장을 다
                      하기 때문이다. 중재는 집을 하나만 고르되 진 쪽을 지우지 않고
                      보조로 남긴다. 그 구분이 없으면 "왜 같은 룰이 두 군데에
                      있나" 를 읽을 수 없다. 주 근거가 먼저 온다(API 가 정렬한다).
                    -->
                    <div v-for="rule in (src.rules || [])" :key="`${src.us.id}-${rule.seq}-${rule.title}`"
                      class="trace-rule"
                      :class="{ 'trace-rule--supporting': rule.evidence_role === 'supporting' }">
                      <div class="trace-rule__header">
                        <!--
                          "보조" 는 **왜 같은 룰이 두 군데에 나오는지**를 설명하는
                          말이다. 뜻을 모르면 중복으로만 보인다 — 호버로 알려 준다.
                        -->
                        <span v-if="rule.evidence_role === 'supporting'"
                          class="trace-rule__role tipped" tabindex="0"
                          data-tip="이 룰은 다른 업무 단계에 더 가깝습니다. 여기서는 참고로만 함께 보여 줍니다 — 같은 룰이 두 곳에 보이는 이유입니다.">보조</span>
                        <!--
                          순번은 **있을 때만** 보여 준다. 영속 엣지 경로는 순번을
                          싣지 않아(`traceability.py` 의 `"seq": ""`) 전건이 '—' 로
                          찍혔다 — 모든 줄에 같은 자리를 차지하는 빈 배지였다.
                          실측(2026-10-01): 설계 graph 의 `Rule` 에는 순번 속성이
                          **컬럼에도 `__ext` 에도 없다**(68/68). 옛 유도 경로만
                          `BusinessLogic.sequence` 를 싣는다. 그쪽에서는 뜻이 있다.
                        -->
                        <span v-if="rule.seq" class="trace-rule__seq tipped" tabindex="0"
                          :class="{ 'trace-rule__seq--coupled': rule.coupled_domain }"
                          data-tip="원본 코드에서 이 룰이 몇 번째로 나오는지">
                          {{ rule.seq }}
                        </span>
                        <span v-if="rule.coupled_domain" class="trace-rule__domain tipped" tabindex="0"
                          :data-tip="`이 룰은 다른 업무(${rule.coupled_domain})와도 관련이 있습니다`">
                          ★{{ rule.coupled_domain }}
                        </span>
                        <span class="trace-rule__title">{{ rule.title }}</span>
                      </div>
                      <div v-if="rule.given || rule.when || rule.then" class="trace-rule__gwt">
                        <div v-if="rule.given" class="trace-rule__gwt-row">
                          <span class="trace-rule__gwt-label">Given</span>
                          <span class="trace-rule__gwt-text">{{ rule.given }}</span>
                        </div>
                        <div v-if="rule.when" class="trace-rule__gwt-row">
                          <span class="trace-rule__gwt-label">When</span>
                          <span class="trace-rule__gwt-text">{{ rule.when }}</span>
                        </div>
                        <div v-if="rule.then" class="trace-rule__gwt-row">
                          <span class="trace-rule__gwt-label">Then</span>
                          <span class="trace-rule__gwt-text">{{ rule.then }}</span>
                        </div>
                      </div>
                    </div>

                    <!-- Functions: code location + READS/WRITES tables -->
                    <div v-for="(fn, fIdx) in (src.functions || [])" :key="fn.id" class="trace-func">
                      <div class="trace-func__header">
                        <span class="trace-step__badge trace-step__badge--func">FN</span>
                        <span class="trace-func__name">{{ fn.name || fn.id }}</span>
                        <span v-if="fn.location" class="trace-func__location">{{ fn.location }}</span>
                      </div>
                      <div v-if="fn.summary" class="trace-func__summary">{{ fn.summary }}</div>
                      <div v-if="fn.code" class="trace-func__code-wrap">
                        <button class="trace-func__code-toggle" @click="toggleBL(`code-${sIdx}-${fIdx}`)">
                          <span>{{ expandedBLs.has(`code-${sIdx}-${fIdx}`) ? '▼' : '▶' }}</span>
                          원본 코드 보기
                        </button>
                        <pre v-if="expandedBLs.has(`code-${sIdx}-${fIdx}`)" class="trace-func__code"><code>{{ fn.code }}</code></pre>
                      </div>
                      <!-- Tables -->
                      <div v-if="fn.tables?.length" class="trace-tables">
                        <div class="trace-tables__title">
                          관련 테이블
                          <span class="trace-legend__inline">
                            — <b>간접</b>은 이 기능이 직접 다루지 않고
                            <b>다른 기능을 거쳐</b> 닿는다는 뜻
                          </span>
                        </div>
                        <div v-for="tbl in fn.tables" :key="tbl.name" class="trace-table">
                          <div class="trace-table__header">
                            <span class="trace-table__name">{{ tbl.name }}</span>
                            <!--
                              ⚠ 이 배지가 **근거의 정직함**을 지킨다 (2026-10-21 · ISS-61).
                              이 코드베이스는 SQL 이 DAO 에 있고 규칙은 서비스에 있어,
                              직접 치는 것만 세면 출처 테이블이 0 이 된다. 그래서 호출
                              한 다리 건너 닿는 것도 싣되, **직접인 척하지 않는다.**

                              그리고 **접근 종류마다** 붙인다 (2026-10-22) — 같은 표를
                              직접 읽고 경유로 쓰는 경우가 실제로 있다.
                            -->
                            <span v-for="a in tbl.accesses" :key="a.op" class="trace-access">
                              <span class="trace-table__access"
                                :class="a.op === 'READS' ? 'trace-table__access--reads' : 'trace-table__access--writes'">
                                {{ a.op }}
                              </span>
                              <span v-if="a.via === 'call'" class="trace-table__via"
                                :title="`이 기능이 직접 ${a.op === 'READS' ? '읽지' : '쓰지'} 않고 다른 기능을 거쳐 닿는다`">
                                간접
                              </span>
                            </span>
                          </div>
                          <div v-if="tbl.columns?.length" class="trace-table__cols">
                            <span v-for="col in tbl.columns" :key="col.name" class="trace-table__col">
                              <strong v-if="col.pk">*</strong>{{ col.name }}<span class="trace-table__col-type">{{ col.type }}</span>
                            </span>
                          </div>
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </template>

            <div v-else class="trace-empty">
              이 노드에 연결된 User Story 가 없습니다
            </div>

          </div>
          <div v-else class="trace-empty">
            출처 탭을 선택하면 자동으로 조회됩니다
          </div>
        </div>

        </fieldset>
      </div>
    </div>

    <!-- GWT Detail Modal -->
    <div v-if="showGWTDetailModal" class="gwt-detail-modal-overlay" @click.self="closeGWTDetailModal">
      <div class="gwt-detail-modal">
        <div class="gwt-detail-modal__header">
          <h3 class="gwt-detail-modal__title">Given / When / Then Details</h3>
          <button class="gwt-detail-modal__close" @click="closeGWTDetailModal" title="Close">
            ×
          </button>
        </div>
        
        <div class="gwt-detail-modal__content">
          <!-- Business Flow Description -->
          <div v-if="form.gwtSets.length > 0 && (form.gwtSets[0].scenarioDescription || getGWTDescription(form.gwtSets[0]))" class="gwt-description-header">
            <div class="gwt-description__label">Business Flow:</div>
            <div class="gwt-description__text">{{ form.gwtSets[0].scenarioDescription || getGWTDescription(form.gwtSets[0]) }}</div>
          </div>
          
          <!-- Single GWT Table: Properties as columns, Test cases as rows -->
          <div v-if="form.gwtSets.length > 0" class="gwt-unified-table">
            <table v-if="gwtLayoutMode === 'table'" class="gwt-decision-table">
              <thead>
                <!-- Section Header Row: Given/When/Then groups -->
                <tr>
                  <th class="gwt-decision-table__row-header-col" rowspan="2"></th>
                  <!-- Given Section Header -->
                  <th 
                    v-if="form.gwtSets[0]?.given"
                    :colspan="Math.max(getAvailableProperties(form.gwtSets[0], 'given').length, 1)"
                    class="gwt-decision-table__section-header gwt-decision-table__section-header--given"
                  >
                    <div class="gwt-decision-table__section-title">Given</div>
                    <div class="gwt-decision-table__section-subtitle">
                      {{ nodeLabel === 'Policy' ? (getPolicyMappedGiven() || form.gwtSets[0].given.name) : form.gwtSets[0].given.name }}
                    </div>
                  </th>
                  <!-- When Section Header -->
                  <th 
                    v-if="form.gwtSets[0]?.when"
                    :colspan="Math.max(getAvailableProperties(form.gwtSets[0], 'when').length, 1)"
                    class="gwt-decision-table__section-header gwt-decision-table__section-header--when"
                  >
                    <div class="gwt-decision-table__section-title">When</div>
                    <div class="gwt-decision-table__section-subtitle">{{ form.gwtSets[0].when.name }}</div>
                  </th>
                  <!-- Then Section Header -->
                  <th 
                    v-if="form.gwtSets[0]?.then"
                    :colspan="Math.max(getAvailableProperties(form.gwtSets[0], 'then').length, 1)"
                    class="gwt-decision-table__section-header gwt-decision-table__section-header--then"
                  >
                    <div class="gwt-decision-table__section-title">Then</div>
                    <div class="gwt-decision-table__section-subtitle">{{ form.gwtSets[0].then.name }}</div>
                  </th>
                  <th class="gwt-decision-table__action-col" rowspan="2"></th>
                </tr>
                <!-- Field Names Row -->
                <tr>
                  <!-- Given Field Names -->
                  <template v-if="form.gwtSets[0]?.given">
                    <template v-if="getAvailableProperties(form.gwtSets[0], 'given').length > 0">
                      <th
                        v-for="prop in getAvailableProperties(form.gwtSets[0], 'given')"
                        :key="`given-${prop.name}`"
                        class="gwt-decision-table__property-col"
                        :title="prop.name"
                      >
                        {{ gwtPropLabel(prop) }}
                      </th>
                    </template>
                    <th v-else class="gwt-decision-table__property-col">
                      (No properties)
                    </th>
                  </template>
                  <!-- When Field Names -->
                  <template v-if="form.gwtSets[0]?.when">
                    <th
                      v-for="prop in getAvailableProperties(form.gwtSets[0], 'when')"
                      :key="`when-${prop.name}`"
                      class="gwt-decision-table__property-col"
                      :title="prop.name"
                    >
                      {{ gwtPropLabel(prop) }}
                    </th>
                  </template>
                  <!-- Then Field Names -->
                  <template v-if="form.gwtSets[0]?.then">
                    <th
                      v-for="prop in getAvailableProperties(form.gwtSets[0], 'then')"
                      :key="`then-${prop.name}`"
                      class="gwt-decision-table__property-col"
                      :title="prop.name"
                    >
                      {{ gwtPropLabel(prop) }}
                    </th>
                  </template>
                </tr>
              </thead>
              <tbody>
                <tr 
                  v-for="(gwtSet, rowIndex) in form.gwtSets" 
                  :key="rowIndex"
                  class="gwt-decision-table__row"
                >
                  <td class="gwt-decision-table__row-header-cell">{{ rowIndex + 1 }}</td>
                  <!-- Given Values -->
                  <template v-if="form.gwtSets[0]?.given">
                    <template v-if="getAvailableProperties(form.gwtSets[0], 'given').length > 0">
                      <td 
                        v-for="prop in getAvailableProperties(form.gwtSets[0], 'given')" 
                        :key="`given-${prop.name}-${rowIndex}`"
                        class="gwt-decision-table__value-cell"
                      >
                        <!-- Enum: Use select dropdown -->
                        <select
                          v-if="gwtSet.given && gwtSet.given.fieldValues && getInputTypeForProperty(prop) === 'select'"
                          class="gwt-decision-table__input"
                          :value="formatFieldValueForInput(gwtSet.given.fieldValues[prop.name], prop)"
                          @change="updateFieldValue(gwtSet, 'given', prop.name, $event.target.value)"
                          :disabled="saving"
                        >
                          <option value="">-- Select --</option>
                          <option 
                            v-for="item in (prop.enumItems || [])" 
                            :key="item" 
                            :value="item"
                          >
                            {{ item }}
                          </option>
                        </select>
                        <!-- Checkbox for boolean -->
                        <input
                          v-else-if="gwtSet.given && gwtSet.given.fieldValues && getInputTypeForProperty(prop) === 'checkbox'"
                          class="gwt-decision-table__input"
                          type="checkbox"
                          :checked="parseBooleanValue(gwtSet.given.fieldValues[prop.name])"
                          @change="updateFieldValue(gwtSet, 'given', prop.name, $event.target.checked)"
                          :disabled="saving"
                        />
                        <!-- ValueObject: Show button to open editor modal -->
                        <div
                          v-else-if="gwtSet.given && gwtSet.given.fieldValues && (prop.fieldType === 'valueObject' || String(prop.type).toLowerCase() === 'valueobject')"
                          class="gwt-vo-editor-wrapper"
                        >
                          <textarea
                            class="gwt-decision-table__input gwt-decision-table__textarea"
                            :value="formatFieldValueForInput(gwtSet.given.fieldValues[prop.name], prop)"
                            @input="updateFieldValue(gwtSet, 'given', prop.name, $event.target.value)"
                            :disabled="saving"
                            :placeholder="getPlaceholderForProperty(prop)"
                            rows="2"
                            readonly
                          />
                          <button
                            class="gwt-vo-editor-btn"
                            @click="openVoEditor(gwtSet, 'given', prop.name, prop)"
                            :disabled="saving"
                            title="ValueObject 구조 편집"
                          >
                            ✏️
                          </button>
                        </div>
                        <!-- Other input types -->
                        <input
                          v-else-if="gwtSet.given && gwtSet.given.fieldValues"
                          class="gwt-decision-table__input"
                          :type="getInputTypeForProperty(prop)"
                          :value="formatFieldValueForInput(gwtSet.given.fieldValues[prop.name], prop)"
                          @input="updateFieldValue(gwtSet, 'given', prop.name, $event.target.value)"
                          :disabled="saving"
                          :placeholder="getPlaceholderForProperty(prop)"
                          :step="prop.type && (prop.type.includes('Decimal') || prop.type.includes('BigDecimal') || prop.type.includes('Double') || prop.type.includes('Float')) ? '0.01' : undefined"
                        />
                        <span v-else class="gwt-decision-table__empty">-</span>
                      </td>
                    </template>
                    <td v-else class="gwt-decision-table__value-cell">
                      <span class="gwt-decision-table__empty">No properties available</span>
                    </td>
                  </template>
                  <!-- When Values -->
                  <template v-if="form.gwtSets[0]?.when">
                    <td 
                      v-for="prop in getAvailableProperties(form.gwtSets[0], 'when')" 
                      :key="`when-${prop.name}-${rowIndex}`"
                      class="gwt-decision-table__value-cell"
                    >
                      <!-- Enum: Use select dropdown -->
                      <select
                        v-if="gwtSet.when && gwtSet.when.fieldValues && getInputTypeForProperty(prop) === 'select'"
                        class="gwt-decision-table__input"
                        :value="formatFieldValueForInput(gwtSet.when.fieldValues[prop.name], prop)"
                        @change="updateFieldValue(gwtSet, 'when', prop.name, $event.target.value)"
                        :disabled="saving"
                      >
                        <option value="">-- Select --</option>
                        <option 
                          v-for="item in (prop.enumItems || [])" 
                          :key="item" 
                          :value="item"
                        >
                          {{ item }}
                        </option>
                      </select>
                      <!-- Checkbox for boolean -->
                      <input
                        v-else-if="gwtSet.when && gwtSet.when.fieldValues && getInputTypeForProperty(prop) === 'checkbox'"
                        class="gwt-decision-table__input"
                        type="checkbox"
                        :checked="parseBooleanValue(gwtSet.when.fieldValues[prop.name])"
                        @change="updateFieldValue(gwtSet, 'when', prop.name, $event.target.checked)"
                        :disabled="saving"
                      />
                      <!-- ValueObject: Show button to open editor modal -->
                      <div
                        v-else-if="gwtSet.when && gwtSet.when.fieldValues && (prop.fieldType === 'valueObject' || String(prop.type).toLowerCase() === 'valueobject')"
                        class="gwt-vo-editor-wrapper"
                      >
                        <textarea
                          class="gwt-decision-table__input gwt-decision-table__textarea"
                          :value="formatFieldValueForInput(gwtSet.when.fieldValues[prop.name], prop)"
                          @input="updateFieldValue(gwtSet, 'when', prop.name, $event.target.value)"
                          :disabled="saving"
                          :placeholder="getPlaceholderForProperty(prop)"
                          rows="2"
                          readonly
                        />
                        <button
                          class="gwt-vo-editor-btn"
                          @click="openVoEditor(gwtSet, 'when', prop.name, prop)"
                          :disabled="saving"
                          title="ValueObject 구조 편집"
                        >
                          ✏️
                        </button>
                      </div>
                      <!-- Other input types -->
                      <input
                        v-else-if="gwtSet.when && gwtSet.when.fieldValues"
                        class="gwt-decision-table__input"
                        :type="getInputTypeForProperty(prop)"
                        :value="formatFieldValueForInput(gwtSet.when.fieldValues[prop.name], prop)"
                        @input="updateFieldValue(gwtSet, 'when', prop.name, $event.target.value)"
                        :disabled="saving"
                        :placeholder="getPlaceholderForProperty(prop)"
                        :step="prop.type && (prop.type.includes('Decimal') || prop.type.includes('BigDecimal') || prop.type.includes('Double') || prop.type.includes('Float')) ? '0.01' : undefined"
                      />
                      <span v-else class="gwt-decision-table__empty">-</span>
                    </td>
                  </template>
                  <!-- Then Values -->
                  <template v-if="form.gwtSets[0]?.then">
                    <td 
                      v-for="prop in getAvailableProperties(form.gwtSets[0], 'then')" 
                      :key="`then-${prop.name}-${rowIndex}`"
                      class="gwt-decision-table__value-cell"
                    >
                      <!-- Enum: Use select dropdown -->
                      <select
                        v-if="gwtSet.then && gwtSet.then.fieldValues && getInputTypeForProperty(prop) === 'select'"
                        class="gwt-decision-table__input"
                        :value="formatFieldValueForInput(gwtSet.then.fieldValues[prop.name], prop)"
                        @change="updateFieldValue(gwtSet, 'then', prop.name, $event.target.value)"
                        :disabled="saving"
                      >
                        <option value="">-- Select --</option>
                        <option 
                          v-for="item in (prop.enumItems || [])" 
                          :key="item" 
                          :value="item"
                        >
                          {{ item }}
                        </option>
                      </select>
                      <!-- Checkbox for boolean -->
                      <input
                        v-else-if="gwtSet.then && gwtSet.then.fieldValues && getInputTypeForProperty(prop) === 'checkbox'"
                        class="gwt-decision-table__input"
                        type="checkbox"
                        :checked="parseBooleanValue(gwtSet.then.fieldValues[prop.name])"
                        @change="updateFieldValue(gwtSet, 'then', prop.name, $event.target.checked)"
                        :disabled="saving"
                      />
                      <!-- ValueObject: Show button to open editor modal -->
                      <div
                        v-else-if="gwtSet.then && gwtSet.then.fieldValues && (prop.fieldType === 'valueObject' || String(prop.type).toLowerCase() === 'valueobject')"
                        class="gwt-vo-editor-wrapper"
                      >
                        <textarea
                          class="gwt-decision-table__input gwt-decision-table__textarea"
                          :value="formatFieldValueForInput(gwtSet.then.fieldValues[prop.name], prop)"
                          @input="updateFieldValue(gwtSet, 'then', prop.name, $event.target.value)"
                          :disabled="saving"
                          :placeholder="getPlaceholderForProperty(prop)"
                          rows="2"
                          readonly
                        />
                        <button
                          class="gwt-vo-editor-btn"
                          @click="openVoEditor(gwtSet, 'then', prop.name, prop)"
                          :disabled="saving"
                          title="ValueObject 구조 편집"
                        >
                          ✏️
                        </button>
                      </div>
                      <!-- Other input types -->
                      <input
                        v-else-if="gwtSet.then && gwtSet.then.fieldValues"
                        class="gwt-decision-table__input"
                        :type="getInputTypeForProperty(prop)"
                        :value="formatFieldValueForInput(gwtSet.then.fieldValues[prop.name], prop)"
                        @input="updateFieldValue(gwtSet, 'then', prop.name, $event.target.value)"
                        :disabled="saving"
                        :placeholder="getPlaceholderForProperty(prop)"
                        :step="prop.type && (prop.type.includes('Decimal') || prop.type.includes('BigDecimal') || prop.type.includes('Double') || prop.type.includes('Float')) ? '0.01' : undefined"
                      />
                      <span v-else class="gwt-decision-table__empty">-</span>
                    </td>
                  </template>
                  <td class="gwt-decision-table__action-cell">
                    <button
                      class="gwt-decision-table__remove"
                      @click="removeGWTSet(rowIndex)"
                      :disabled="saving || form.gwtSets.length === 1"
                      title="Remove test case"
                    >
                      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                        <polyline points="3 6 5 6 21 6"></polyline>
                        <path d="M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6m3 0V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2"></path>
                      </svg>
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>

            <!-- CARD LAYOUT: one card per test case, only set properties shown -->
            <div v-else class="gwt-card-list">
              <div
                v-for="(gwtSet, rowIndex) in form.gwtSets"
                :key="`gwt-card-${rowIndex}`"
                class="gwt-card"
              >
                <div class="gwt-card__header">
                  <span class="gwt-card__index">시나리오 {{ rowIndex + 1 }}</span>
                  <button
                    class="gwt-card__remove"
                    :disabled="saving || form.gwtSets.length === 1"
                    title="시나리오 삭제"
                    @click="removeGWTSet(rowIndex)"
                  >
                    삭제
                  </button>
                </div>

                <!-- Natural-language scenario input -->
                <div class="gwt-card__nl">
                  <textarea
                    class="gwt-card__nl-input"
                    :value="gwtNlText[rowIndex] || ''"
                    rows="2"
                    :disabled="saving || gwtNlBusy[rowIndex]"
                    placeholder="자연어로 시나리오를 입력하세요. 예: 계좌 잔액이 25달러일 때 20달러 출금을 요청하면 거래가 승인되고 잔액은 5달러가 된다"
                    @input="gwtNlText = { ...gwtNlText, [rowIndex]: $event.target.value }"
                  />
                  <button
                    class="gwt-card__nl-btn"
                    :disabled="saving || gwtNlBusy[rowIndex] || !(gwtNlText[rowIndex] || '').trim()"
                    @click="applyNLToCard(rowIndex)"
                  >
                    {{ gwtNlBusy[rowIndex] ? '해석 중…' : '자연어 적용' }}
                  </button>
                </div>
                <div v-if="gwtNlError[rowIndex]" class="gwt-card__nl-error">
                  {{ gwtNlError[rowIndex] }}
                </div>
                <div v-if="gwtNlNotice[rowIndex]" class="gwt-card__nl-notice">
                  {{ gwtNlNotice[rowIndex] }}
                </div>

                <!-- 모호한 입력 → 구체화된 추천 시나리오 확인 -->
                <div v-if="gwtNlSuggestion[rowIndex]" class="gwt-card__nl-suggest">
                  <p class="gwt-card__nl-suggest-msg">
                    입력된 시나리오가 구체적이지 않습니다. 다음과 같은 추천 시나리오로 생성 하시겠습니까?
                  </p>
                  <p class="gwt-card__nl-suggest-scenario">
                    “{{ gwtNlSuggestion[rowIndex].scenario }}”
                  </p>
                  <div class="gwt-card__nl-suggest-actions">
                    <button
                      class="gwt-card__nl-suggest-btn gwt-card__nl-suggest-btn--yes"
                      :disabled="saving || gwtNlBusy[rowIndex]"
                      @click="acceptNlSuggestion(rowIndex)"
                    >
                      네
                    </button>
                    <button
                      class="gwt-card__nl-suggest-btn gwt-card__nl-suggest-btn--no"
                      :disabled="saving || gwtNlBusy[rowIndex]"
                      @click="declineNlSuggestion(rowIndex)"
                    >
                      아니오
                    </button>
                  </div>
                </div>

                <!-- Given / When / Then sections -->
                <div class="gwt-card__sections">
                  <div
                    v-for="sec in gwtSectionKeys(gwtSet)"
                    :key="sec"
                    class="gwt-card__section"
                    :class="`gwt-card__section--${sec}`"
                  >
                    <div class="gwt-card__section-head">
                      <span class="gwt-card__section-title">{{ gwtSectionTitle(sec) }}</span>
                      <span class="gwt-card__section-subtitle">{{ gwtSectionSubtitle(gwtSet, sec) }}</span>
                    </div>

                    <div
                      v-if="getCardSectionProps(gwtSet, sec).length === 0"
                      class="gwt-card__empty"
                    >
                      설정된 속성이 없습니다.
                    </div>
                    <div
                      v-for="prop in getCardSectionProps(gwtSet, sec)"
                      :key="`${sec}-${prop.name}`"
                      class="gwt-card__field"
                    >
                      <label class="gwt-card__field-label" :title="prop.name">
                        {{ gwtPropLabel(prop) }}
                        <span v-if="prop.source === 'aggregate'" class="gwt-card__src-badge">상태</span>
                      </label>
                      <div class="gwt-card__field-control">
                        <GwtFieldInput
                          :model-value="gwtSet[sec].fieldValues[prop.name]"
                          :prop="prop"
                          :disabled="saving"
                          @update:model-value="updateFieldValue(gwtSet, sec, prop.name, $event)"
                          @edit-vo="openVoEditor(gwtSet, sec, prop.name, prop)"
                        />
                        <button
                          class="gwt-card__field-remove"
                          :disabled="saving"
                          title="속성 제거"
                          @click="removePropertyFromCard(gwtSet, sec, prop.name)"
                        >
                          ×
                        </button>
                      </div>
                    </div>

                    <!-- Add property picker -->
                    <div class="gwt-card__add-prop">
                      <button
                        class="gwt-card__add-prop-btn"
                        :disabled="saving || getCardUnusedProps(gwtSet, sec).length === 0"
                        @click="toggleCardPicker(rowIndex, sec)"
                      >
                        + 속성 추가
                      </button>
                      <div
                        v-if="gwtCardPickerKey === `${rowIndex}:${sec}`"
                        class="gwt-card__picker"
                      >
                        <button
                          v-for="prop in getCardUnusedProps(gwtSet, sec)"
                          :key="`${prop.source}-${prop.name}`"
                          class="gwt-card__picker-item"
                          :title="prop.name"
                          @click="addPropertyToCard(gwtSet, sec, prop.name); gwtCardPickerKey = null"
                        >
                          <span class="gwt-card__picker-name">
                            {{ gwtPropLabel(prop) }}
                            <span v-if="prop.source === 'aggregate'" class="gwt-card__src-badge">상태</span>
                          </span>
                          <span class="gwt-card__picker-type">{{ prop.type }}</span>
                        </button>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- Add Row Button -->
            <div class="gwt-decision-table__add">
              <button
                class="gwt-decision-table__add-btn"
                @click="addGWTSet"
                :disabled="saving"
                title="Add new test case row"
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                  <line x1="12" y1="5" x2="12" y2="19"></line>
                  <line x1="5" y1="12" x2="19" y2="12"></line>
                </svg>
                Add Row
              </button>
            </div>
          </div>
          
          <!-- Empty State -->
          <div v-else class="gwt-empty-state">
            <div class="gwt-empty-message">No GWT test cases. Click "Add Row" to create one.</div>
            <button
              class="inspector-section__btn"
              @click="addGWTSet"
              :disabled="saving"
              title="Add first test case row"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <line x1="12" y1="5" x2="12" y2="19"></line>
                <line x1="5" y1="12" x2="19" y2="12"></line>
              </svg>
              Add Row
            </button>
          </div>
        </div>
        
        <div class="gwt-detail-modal__footer">
          <div class="gwt-layout-toggle" role="group" aria-label="레이아웃 전환">
            <span class="gwt-layout-toggle__label">레이아웃</span>
            <button
              class="gwt-layout-toggle__btn"
              :class="{ 'gwt-layout-toggle__btn--active': gwtLayoutMode === 'card' }"
              @click="gwtLayoutMode = 'card'"
            >
              카드
            </button>
            <button
              class="gwt-layout-toggle__btn"
              :class="{ 'gwt-layout-toggle__btn--active': gwtLayoutMode === 'table' }"
              @click="gwtLayoutMode = 'table'"
            >
              테이블
            </button>
          </div>
          <button class="inspector-section__btn" @click="closeGWTDetailModal">Close</button>
        </div>
      </div>
    </div>
  </div>

  <!-- ValueObject Editor Modal -->
  <div v-if="voEditorModal.open" class="vo-editor-modal-overlay" @click.self="closeVoEditor">
    <div class="vo-editor-modal">
      <div class="vo-editor-modal__header">
        <h3 class="vo-editor-modal__title">
          ValueObject 편집: {{ voEditorModal.propName }}
        </h3>
        <button class="vo-editor-modal__close" @click="closeVoEditor">×</button>
      </div>
      <div class="vo-editor-modal__content">
        <div v-if="!voEditorModal.prop?.voFields || voEditorModal.prop.voFields.length === 0" class="vo-editor-empty">
          <p>ValueObject 필드 정보가 없습니다.</p>
        </div>
        <div v-else class="vo-editor-fields">
          <div 
            v-for="field in voEditorModal.prop.voFields" 
            :key="field.name"
            class="vo-editor-field"
          >
            <label class="vo-editor-field__label">
              <span class="vo-editor-field__name">{{ field.name }}</span>
              <span class="vo-editor-field__type">{{ field.type || 'String' }}</span>
            </label>
            <!-- Checkbox for boolean -->
            <input
              v-if="getVoFieldInputType(field.type) === 'checkbox'"
              class="vo-editor-field__input"
              type="checkbox"
              :checked="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @change="updateVoFieldValue(field.name, $event.target.checked)"
              :disabled="saving"
            />
            <!-- Number input -->
            <input
              v-else-if="getVoFieldInputType(field.type) === 'number'"
              class="vo-editor-field__input"
              type="number"
              :value="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @input="updateVoFieldValue(field.name, $event.target.value)"
              :disabled="saving"
              :step="field.type && (field.type.includes('Decimal') || field.type.includes('BigDecimal') || field.type.includes('Double') || field.type.includes('Float')) ? '0.01' : undefined"
            />
            <!-- Date input -->
            <input
              v-else-if="getVoFieldInputType(field.type) === 'date'"
              class="vo-editor-field__input"
              type="date"
              :value="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @input="updateVoFieldValue(field.name, $event.target.value)"
              :disabled="saving"
            />
            <!-- Datetime input -->
            <input
              v-else-if="getVoFieldInputType(field.type) === 'datetime-local'"
              class="vo-editor-field__input"
              type="datetime-local"
              :value="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @input="updateVoFieldValue(field.name, $event.target.value)"
              :disabled="saving"
            />
            <!-- Time input -->
            <input
              v-else-if="getVoFieldInputType(field.type) === 'time'"
              class="vo-editor-field__input"
              type="time"
              :value="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @input="updateVoFieldValue(field.name, $event.target.value)"
              :disabled="saving"
            />
            <!-- Text input -->
            <input
              v-else
              class="vo-editor-field__input"
              type="text"
              :value="formatVoFieldValueForInput(voEditorModal.fieldValues[field.name], field.type)"
              @input="updateVoFieldValue(field.name, $event.target.value)"
              :disabled="saving"
            />
          </div>
        </div>
      </div>
      <div class="vo-editor-modal__footer">
        <button class="vo-editor-modal__btn vo-editor-modal__btn--cancel" @click="closeVoEditor">
          취소
        </button>
        <button 
          class="vo-editor-modal__btn vo-editor-modal__btn--save" 
          @click="saveVoEditor"
          :disabled="saving"
        >
          저장
        </button>
      </div>
    </div>
  </div>

  <!-- Figma Schema Capture Modal -->
  <div v-if="showFigmaSchemaModal" class="figma-schema-modal__backdrop" @click.self="closeFigmaSchemaModal">
    <div class="figma-schema-modal">
      <div class="figma-schema-modal__header">
        <h3>Figma Schema Capture</h3>
        <button class="figma-schema-modal__close" @click="closeFigmaSchemaModal">&times;</button>
      </div>
      <div class="figma-schema-modal__body">
        <p>To export wireframes to Figma, we need to capture Figma's clipboard format once.</p>
        <ol>
          <li>Open Figma and create any simple shape (e.g., a rectangle)</li>
          <li>Select and copy it (<kbd>Ctrl+C</kbd> / <kbd>Cmd+C</kbd>)</li>
          <li>Click the input below and paste (<kbd>Ctrl+V</kbd> / <kbd>Cmd+V</kbd>)</li>
        </ol>
        <div
          class="figma-schema-modal__paste-area"
          contenteditable="true"
          @paste.prevent="onFigmaSchemaPaste"
          tabindex="0"
        >
          Click here and paste from Figma (Ctrl+V)
        </div>
        <div v-if="figmaError" class="inspector-alert error" style="margin-top:8px;">{{ figmaError }}</div>
      </div>
    </div>
  </div>

  <!-- Floating Figma sync toast — outside every v-if so it always renders.
       Teleport to body so it sits above FrameEditor / modals / etc. -->
  <Teleport to="body">
    <Transition name="figma-toast">
      <div
        v-if="figmaPushStatus"
        class="figma-sync-toast"
        :class="`figma-sync-toast--${figmaPushStatus}`"
        role="status"
      >
        <svg v-if="figmaPushStatus === 'pushing'" class="figma-sync-toast__spin" width="16" height="16" viewBox="0 0 24 24">
          <circle cx="12" cy="12" r="10" fill="none" stroke="currentColor" stroke-width="2.5" stroke-dasharray="31.4 31.4" />
        </svg>
        <svg v-else-if="figmaPushStatus === 'success' || figmaPushStatus === 'saved'" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <polyline points="20 6 9 17 4 12" />
        </svg>
        <svg v-else-if="figmaPushStatus === 'error'" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5">
          <circle cx="12" cy="12" r="10" /><line x1="12" y1="8" x2="12" y2="12" /><line x1="12" y1="16" x2="12.01" y2="16" />
        </svg>
        <span>{{ figmaPushMessage }}</span>
      </div>
    </Transition>
  </Teleport>

  <!-- EM1 — ReadModel CQRS 보기/편집 모달 (탭 바 우측 ⚡ CQRS 버튼에서 열림) -->
  <ReadModelCQRSConfigModal
    :visible="showCqrsModal"
    :read-model-id="props.nodeId || node?.id"
    :read-model-data="node?.data"
    @close="showCqrsModal = false"
    @updated="emit('updated')"
  />
</template>

<style scoped>

/* 잠금 껍데기는 **배치를 바꾸지 않는다.** `fieldset` 은 기본 테두리·여백이
   있고 flex 안에서 `min-width: auto` 로 줄어들지 않는 성질이 있어, 그대로 두면
   패널 폭이 틀어진다. `display: contents` 로 상자를 없애면 자식들이 원래 자리에
   그대로 놓인다 — 막는 것은 배치가 아니라 입력이다.

   `:disabled` 는 DOM 상속이라 상자를 없애도 그대로 먹는다. */
.inspector-panel__lockguard {
  display: contents;
  border: 0;
  margin: 0;
  padding: 0;
  min-width: 0;
}
/* 막혔다는 것이 눈에도 보여야 한다 — 배너를 못 본 사람이 왜 안 쳐지는지 안다. */
.inspector-panel__lockguard:disabled :is(input, textarea, select) {
  cursor: not-allowed;
  opacity: 0.65;
}
.inspector-panel {
  display: flex;
  flex-direction: column;
  height: 100%;
  background: var(--color-bg-secondary);
  border-left: 1px solid var(--color-border);
}

.inspector-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--spacing-sm) var(--spacing-md);
  padding-left: calc(var(--spacing-md) + 20px);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-bg-tertiary);
}

.inspector-panel__title {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: 0.875rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.inspector-panel__subtitle {
  font-size: 0.875rem;
  font-weight: 500;
  color: var(--color-text-light);
}

.inspector-panel__node-selector-section {
  padding: var(--spacing-sm) var(--spacing-md);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-bg-secondary);
}

.inspector-panel__node-dropdown {
  width: 100%;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.75rem;
  padding: 6px 10px;
  cursor: pointer;
}

.inspector-panel__node-dropdown:hover {
  border-color: var(--color-accent);
}

.inspector-panel__node-dropdown:focus {
  outline: none;
  border-color: var(--color-accent);
  box-shadow: 0 0 0 2px rgba(var(--color-accent-rgb), 0.2);
}

.inspector-panel__actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.inspector-panel__btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: none;
  border: none;
  color: var(--color-text-light);
  cursor: pointer;
  padding: 4px;
  border-radius: var(--radius-sm);
  transition: all 0.15s ease;
}

.inspector-panel__btn:hover {
  background: var(--color-bg);
  color: var(--color-text);
}

.inspector-panel__btn.primary {
  padding: 5px 8px;
  border: 1px solid var(--color-border);
  background: var(--color-bg);
  color: var(--color-text-bright);
  font-size: 0.7rem;
  font-weight: 600;
}

.inspector-panel__btn.primary:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.inspector-panel__body {
  flex: 1;
  overflow-y: auto;
  padding: var(--spacing-md);
}

.inspector-panel__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  height: 100%;
  text-align: center;
  color: var(--color-text-light);
}

.inspector-panel__empty-icon {
  margin-bottom: var(--spacing-md);
}

.inspector-panel__empty-text {
  font-size: 0.75rem;
  line-height: 1.5;
  margin-bottom: var(--spacing-sm);
}

.inspector-panel__empty-hint {
  font-size: 0.65rem;
  opacity: 0.7;
  max-width: 200px;
}

.inspector-tabs {
  display: flex;
  gap: 6px;
  margin-bottom: var(--spacing-md);
}

.inspector-tab {
  border: 1px solid var(--color-border);
  background: var(--color-bg);
  color: var(--color-text-light);
  padding: 5px 8px;
  border-radius: var(--radius-sm);
  cursor: pointer;
  font-size: 0.7rem;
}

.inspector-tab.active {
  color: var(--color-text-bright);
  border-color: var(--color-accent);
}

/* EM1 — CQRS 버튼은 탭들과 나란히 두되 우측 정렬 */
.inspector-tab--cqrs {
  margin-left: auto;
}

/* Traceability Tab */
.inspector-traceability {
  padding: var(--spacing-sm);
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
  overflow-y: auto;
}

.trace-loading {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  color: var(--color-text-muted);
  padding: var(--spacing-lg);
  justify-content: center;
}

.trace-empty {
  color: var(--color-text-muted);
  text-align: center;
  padding: var(--spacing-lg);
  font-size: 0.85rem;
}

.trace-section {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

/* Source-of-truth view (verification §3.8) — uses theme tokens so it
 * adapts to both dark (default) and light themes via [data-theme] root vars. */
.trace-node-header {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  padding: 10px 12px;
  background: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: 6px;
  color: var(--color-text);
}
.trace-node-header__name {
  font-weight: 600;
  font-size: 0.9rem;
  color: var(--color-text-bright);
}
.trace-node-header__bc {
  margin-left: auto;
  font-size: 0.75rem;
  color: var(--color-text-light);
  font-style: italic;
}

.trace-sources {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.trace-sources__caption {
  font-size: 0.8rem;
  color: var(--color-text-light);
  padding: 4px 0;
}

.trace-source {
  border: 1px solid var(--color-border);
  border-radius: 6px;
  background: var(--color-bg-secondary);
  overflow: hidden;
}
.trace-source--ungrounded {
  opacity: 0.78;
}
.trace-source--ungrounded .trace-source__header {
  background: transparent;
}
.trace-source__empty {
  font-size: 0.78rem;
  color: var(--color-text-light);
  font-style: italic;
  padding: 4px 0;
}
.trace-source__header {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 10px 12px;
  background: transparent;
  border: none;
  cursor: pointer;
  text-align: left;
  font-size: 0.85rem;
  color: var(--color-text);
}
.trace-source__header:hover {
  background: var(--color-bg-tertiary);
}
.trace-source__toggle {
  font-size: 0.7rem;
  color: var(--color-text-light);
  flex-shrink: 0;
}
.trace-source__usid {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-weight: 600;
  font-size: 0.8rem;
  flex-shrink: 0;
  color: var(--color-text-bright);
}
.trace-source__role {
  color: var(--color-text-light);
  font-style: italic;
  margin-right: 4px;
}
.trace-source__action {
  flex: 1 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--color-text);
}
.trace-source__rule-count {
  flex-shrink: 0;
  font-size: 0.7rem;
  color: #a5b4fc;
  background: rgba(99, 102, 241, 0.18);
  padding: 2px 8px;
  border-radius: 10px;
  font-weight: 600;
}
.trace-source__rule-count--zero {
  color: var(--color-text-light);
  background: var(--color-bg-tertiary);
  font-weight: 500;
}
.trace-source__body {
  padding: 10px 12px 12px 32px;
  display: flex;
  flex-direction: column;
  gap: 10px;
  border-top: 1px dashed var(--color-border);
  background: var(--color-bg-tertiary);
}

.trace-rule {
  border-left: 2px solid rgba(129, 140, 248, 0.55);
  padding-left: 10px;
}
.trace-rule__header {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 4px;
}
/* 보조 근거 — 지우지 않고 남기되 주 근거보다 약하게 보인다. */
.trace-rule--supporting { opacity: 0.72; }
.trace-rule__role {
  flex-shrink: 0;
  font-size: 0.65rem; font-weight: 700; line-height: 1.5;
  color: #6d4c00; background: #fff8e1; border: 1px solid #ffe082;
  padding: 0 5px; border-radius: 4px;
  /* 설명이 달려 있다는 것을 보이게 한다 — 모르면 호버할 생각을 못 한다. */
  cursor: help;
  text-decoration: underline dotted rgba(109, 76, 0, 0.5);
  text-underline-offset: 2px;
}
.trace-rule__seq {
  cursor: help;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-size: 0.7rem;
  font-weight: 600;
  color: #c7d2fe;
  background: rgba(99, 102, 241, 0.22);
  padding: 1px 6px;
  border-radius: 3px;
  min-width: 32px;
  text-align: center;
  flex-shrink: 0;
}
.trace-rule__seq--coupled {
  background: rgba(245, 158, 11, 0.22);
  color: #fcd34d;
}
.trace-rule__domain {
  font-size: 0.7rem;
  color: #fcd34d;
}
.trace-rule__title {
  font-size: 0.83rem;
  line-height: 1.4;
  color: var(--color-text);
}
.trace-rule__gwt {
  display: flex;
  flex-direction: column;
  gap: 3px;
  margin-top: 6px;
  padding: 6px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: 4px;
}
.trace-rule__gwt-row {
  display: flex;
  gap: 8px;
  font-size: 0.75rem;
  align-items: baseline;
}
.trace-rule__gwt-label {
  flex-shrink: 0;
  font-weight: 600;
  color: var(--color-text-light);
  width: 38px;
  font-size: 0.7rem;
  text-transform: uppercase;
}
.trace-rule__gwt-text {
  flex: 1 1 auto;
  word-break: break-word;
  white-space: pre-wrap;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-size: 0.7rem;
  line-height: 1.5;
  color: var(--color-text);
}

/* Primary source emphasis — type-specific (Aggregate → Table, Command/Event → GWT) */
.trace-primary {
  border: 1px solid var(--color-border);
  border-left-width: 3px;
  border-radius: 6px;
  padding: 10px 12px;
  background: var(--color-bg-secondary);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.trace-primary--table {
  border-left-color: #34d399; /* emerald — schema/data signal */
}
.trace-primary--gwt {
  border-left-color: #fbbf24; /* amber — contract/test signal */
}
.trace-primary__title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--color-text-bright);
  letter-spacing: 0.01em;
}
.trace-primary__icon {
  font-size: 1rem;
}
.trace-primary__hint {
  font-weight: 400;
  font-size: 0.7rem;
  color: var(--color-text-light);
  font-style: italic;
}

/* Aggregate → Root Tables */
.trace-primary-table {
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: 4px;
  padding: 8px 10px;
}
.trace-primary-table__header {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.trace-primary-table__name {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-weight: 600;
  font-size: 0.85rem;
  color: var(--color-text-bright);
}
.trace-primary-table__access {
  font-size: 0.65rem;
  font-weight: 700;
  padding: 1px 6px;
  border-radius: 3px;
  letter-spacing: 0.05em;
  /* default = WRITES variant */
  color: #34d399;
  background: rgba(52, 211, 153, 0.15);
}
.trace-primary-table__access--insert,
.trace-primary-table__access--writes {
  color: #34d399;
  background: rgba(52, 211, 153, 0.15);
}
.trace-primary-table__access--update {
  color: #fbbf24;
  background: rgba(251, 191, 36, 0.18);
}
.trace-primary-table__access--delete {
  color: #f87171;
  background: rgba(248, 113, 113, 0.15);
}
.trace-primary-table__access--reads {
  color: #93c5fd;
  background: rgba(96, 165, 250, 0.15);
}
.trace-primary-table__count {
  margin-left: auto;
  font-size: 0.7rem;
  color: var(--color-text-light);
}
.trace-primary-table__cols {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 8px;
}
.trace-primary-table__col {
  font-size: 0.72rem;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  color: var(--color-text);
  background: var(--color-bg-tertiary);
  padding: 1px 6px;
  border-radius: 3px;
}
.trace-primary-table__col-type {
  color: var(--color-text-light);
  font-size: 0.68rem;
}

/* Command/Event → GWT acceptance */
.trace-primary-gwt {
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: 4px;
  padding: 8px 10px;
}
.trace-primary-gwt__header {
  display: flex;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 6px;
  flex-wrap: wrap;
}
.trace-primary-gwt__seq {
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-size: 0.7rem;
  font-weight: 600;
  color: #fcd34d;
  background: rgba(251, 191, 36, 0.18);
  padding: 1px 6px;
  border-radius: 3px;
}
.trace-primary-gwt__title {
  font-size: 0.8rem;
  color: var(--color-text);
  flex: 1 1 auto;
  min-width: 0;
}
.trace-primary-gwt__body {
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.trace-primary-gwt__row {
  display: flex;
  gap: 8px;
  font-size: 0.75rem;
  align-items: baseline;
}
.trace-primary-gwt__label {
  flex-shrink: 0;
  font-weight: 700;
  color: #fcd34d;
  width: 38px;
  font-size: 0.7rem;
  text-transform: uppercase;
  letter-spacing: 0.04em;
}
.trace-primary-gwt__text {
  flex: 1 1 auto;
  word-break: break-word;
  white-space: pre-wrap;
  font-family: var(--font-mono, ui-monospace, SFMono-Regular, monospace);
  font-size: 0.7rem;
  line-height: 1.5;
  color: var(--color-text);
}


.trace-section__title {
  font-size: 0.75rem;
  font-weight: 600;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: var(--color-text-muted);
  padding-bottom: 4px;
  border-bottom: 1px solid var(--color-border);
}

.trace-flow {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  padding: var(--spacing-xs) 0;
}

.trace-flow__node {
  background: var(--color-surface-elevated, rgba(255,255,255,0.06));
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  padding: 2px 8px;
  font-size: 0.8rem;
  font-weight: 500;
  cursor: default;
}

.trace-flow__node--coupled {
  border-color: rgba(251, 191, 36, 0.5);
  background: rgba(251, 191, 36, 0.1);
  color: #fbbf24;
}

.trace-flow__arrow {
  color: var(--color-text-muted);
  font-size: 0.8rem;
}

.trace-coupling {
  font-size: 0.8rem;
  color: var(--color-text);
  padding: 4px 0;
}

.trace-coupling__badge {
  color: #fbbf24;
  margin-right: 2px;
}

.trace-coupling__hint {
  color: var(--color-text-muted);
  font-size: 0.75rem;
}

.trace-bl {
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  overflow: hidden;
}

.trace-bl + .trace-bl {
  margin-top: 4px;
}

.trace-bl__header {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 6px 8px;
  background: none;
  border: none;
  color: var(--color-text);
  font-size: 0.82rem;
  cursor: pointer;
  text-align: left;
}

.trace-bl__header:hover {
  background: rgba(255, 255, 255, 0.04);
}

.trace-bl__toggle {
  font-size: 0.65rem;
  color: var(--color-text-muted);
  flex-shrink: 0;
  width: 12px;
}

.trace-bl__seq {
  font-weight: 600;
  flex-shrink: 0;
  font-size: 0.75rem;
}

.trace-bl__seq--coupled {
  color: #fbbf24;
}

.trace-bl__domain {
  font-size: 0.7rem;
  color: #fbbf24;
  flex-shrink: 0;
}

.trace-bl__title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.trace-bl__body {
  padding: 6px 8px 8px 26px;
  border-top: 1px solid var(--color-border);
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.trace-bl__gwt {
  display: flex;
  gap: 6px;
  font-size: 0.78rem;
  line-height: 1.4;
}

.trace-bl__gwt-label {
  font-weight: 600;
  color: var(--color-text-muted);
  flex-shrink: 0;
  min-width: 42px;
}

.trace-bl__gwt-text {
  color: var(--color-text);
}

.trace-chain {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-xs);
}

.trace-step-arrow {
  text-align: center;
  color: var(--color-text-muted);
  font-size: 0.65rem;
  line-height: 1;
  opacity: 0.5;
}

.trace-step {
  display: flex;
  align-items: flex-start;
  gap: var(--spacing-xs);
  padding: 8px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  font-size: 0.82rem;
  transition: border-color 0.15s;
}

.trace-step:hover {
  border-color: rgba(255, 255, 255, 0.15);
}

.trace-step--bl {
  flex-direction: column;
  gap: var(--spacing-xs);
  background: rgba(236, 72, 153, 0.03);
  border-color: rgba(236, 72, 153, 0.15);
}

.trace-step--func {
  background: rgba(99, 102, 241, 0.03);
  border-color: rgba(99, 102, 241, 0.15);
}

.trace-step__badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 1px 6px;
  border-radius: var(--radius-sm);
  font-size: 0.7rem;
  font-weight: 700;
  flex-shrink: 0;
  color: white;
  background: var(--color-text-muted);
}

.trace-step__badge--command { background: #3b82f6; }
.trace-step__badge--event { background: #f97316; }
.trace-step__badge--aggregate { background: #eab308; color: #000; }
.trace-step__badge--readmodel { background: #22c55e; }
.trace-step__badge--policy { background: #a855f7; }
.trace-step__badge--bc { background: #64748b; }
.trace-step__badge--us { background: #06b6d4; }
.trace-step__badge--bl { background: #ec4899; }
.trace-step__badge--func { background: #6366f1; }

.trace-step__name {
  flex: 1;
  color: var(--color-text);
  line-height: 1.3;
}

.trace-divider {
  border: none;
  border-top: 1px dashed var(--color-border);
  margin: var(--spacing-sm) 0;
}

.trace-func {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
}

.trace-func__header {
  display: flex;
  align-items: center;
  gap: 6px;
}

.trace-func__name {
  font-weight: 600;
  font-size: 0.85rem;
  font-family: 'Consolas', 'Monaco', monospace;
  color: var(--color-text-bright);
}

.trace-func__location {
  font-size: 0.7rem;
  color: var(--color-text-muted);
  font-family: monospace;
  margin-left: auto;
  flex-shrink: 0;
}

.trace-func__summary {
  font-size: 0.78rem;
  color: var(--color-text-muted);
  line-height: 1.5;
  padding: 6px 8px;
  background: rgba(255, 255, 255, 0.02);
  border-radius: var(--radius-sm);
  border-left: 2px solid rgba(99, 102, 241, 0.3);
}

.trace-func__tables {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.trace-func__rw {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 0.72rem;
  padding: 2px 8px;
  border-radius: 10px;
  font-family: monospace;
}

.trace-func__rw--reads {
  background: rgba(59, 130, 246, 0.12);
  color: #60a5fa;
  border: 1px solid rgba(59, 130, 246, 0.2);
}

.trace-func__rw--writes {
  background: rgba(239, 68, 68, 0.12);
  color: #f87171;
  border: 1px solid rgba(239, 68, 68, 0.2);
}

.trace-step--table {
  background: rgba(34, 197, 94, 0.03);
  border-color: rgba(34, 197, 94, 0.15);
}

/* Table details */
.trace-tables {
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: 100%;
}

.trace-tables__title {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--color-text-muted);
  text-transform: uppercase;
  letter-spacing: 0.03em;
}

.trace-table {
  padding: 6px 8px;
  border-radius: var(--radius-sm);
  background: rgba(255, 255, 255, 0.02);
  border: 1px solid var(--color-border);
}

.trace-table__header {
  display: flex;
  align-items: center;
  gap: 6px;
}

.trace-table__name {
  font-weight: 600;
  font-size: 0.8rem;
  font-family: monospace;
  color: var(--color-text-bright);
}

.trace-table__access {
  font-size: 0.6rem;
  font-weight: 700;
  padding: 0 5px;
  border-radius: 8px;
  text-transform: uppercase;
}

/* 호출 한 다리 건너 닿는 테이블 — 직접과 **눈으로 구분**된다 (ISS-61). */
/* 접근 종류와 그 배지를 한 덩어리로 묶는다 (2026-10-22) — 줄바꿈될 때
   `WRITES` 와 `간접` 이 갈라지면 어느 접근의 배지인지 못 읽는다. */
/* 배지 뜻풀이 — **늘 보인다** (2026-10-22). 툴팁은 1초쯤 머물러야 떠서
   읽는 사람이 배지를 모르는 채 지나간다. 가른 것을 읽히게 하려면 적어야 한다. */
.trace-legend { display:flex; flex-wrap:wrap; gap:4px 12px;
  margin:4px 0 8px; font-size:0.62rem; line-height:1.5;
  color:var(--text-tertiary, #94a3b8); }
.trace-legend__item { display:inline-flex; align-items:center; gap:4px; }
/* 뜻풀이가 네 줄이 되면서 한 줄에 다 안 들어간다. 항목을 **통째로** 줄바꿈해
   `READS` 와 그 설명이 갈라지지 않게 한다 — 갈라지면 어느 배지의 설명인지 못 읽는다. */
.trace-legend__item { flex:0 0 auto; max-width:100%; }
/* "배지 없음" 은 배지가 아니라 **배지가 없다는 사실**을 가리킨다. 그래서 색을
   채우지 않고 **점선 테두리**로 둔다 — 진짜 배지와 헷갈리면 안 된다. */
/* ⓘ 안내는 배지가 아니라 **읽는 법**이다. 뜻풀이 넷과 같은 줄에 섞이면
   배지처럼 보이므로 **통째로 한 줄**을 차지하게 둔다. */
.trace-legend__note { flex:1 1 100%; margin-top:4px; font-size:0.58rem;
  color:var(--text-tertiary, #94a3b8); line-height:1.5; }
.trace-legend__none { display:inline-block; padding:0 5px; border-radius:3px;
  border:1px dashed var(--border-subtle, #475569);
  color:var(--text-tertiary, #94a3b8); font-size:0.58rem; white-space:nowrap; }
.trace-legend__inline { font-size:0.62rem; font-weight:400;
  color:var(--text-tertiary, #94a3b8); }

.trace-access { display:inline-flex; align-items:center; gap:3px; margin-right:4px; }
.trace-table__via {
  font-size: 0.6rem;
  font-weight: 600;
  padding: 0 5px;
  border-radius: 8px;
  background: rgba(148, 163, 184, 0.14);
  color: var(--color-text-muted, #94a3b8);
  border: 1px dashed rgba(148, 163, 184, 0.4);
}

.trace-table__access--reads {
  background: rgba(59, 130, 246, 0.15);
  color: #60a5fa;
  border: 1px solid rgba(59, 130, 246, 0.25);
}

.trace-table__access--writes {
  background: rgba(239, 68, 68, 0.15);
  color: #f87171;
  border: 1px solid rgba(239, 68, 68, 0.25);
}

.trace-table__desc {
  font-size: 0.72rem;
  color: var(--color-text-muted);
  margin-top: 2px;
}

.trace-table__cols {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}

.trace-table__col {
  font-size: 0.68rem;
  font-family: monospace;
  color: var(--color-text);
  background: rgba(255, 255, 255, 0.04);
  padding: 1px 5px;
  border-radius: 3px;
  border: 1px solid rgba(255, 255, 255, 0.06);
}

.trace-table__col strong {
  color: #eab308;
  margin-right: 1px;
}

.trace-table__col-type {
  color: var(--color-text-muted);
  margin-left: 3px;
  font-size: 0.62rem;
}

.trace-func__code-wrap {
  margin-top: 2px;
}

.trace-func__code-toggle {
  display: flex;
  align-items: center;
  gap: 4px;
  background: none;
  border: none;
  color: var(--color-accent, #60a5fa);
  font-size: 0.75rem;
  cursor: pointer;
  padding: 2px 0;
}

.trace-func__code-toggle:hover {
  text-decoration: underline;
}

.trace-func__code {
  margin: 4px 0 0;
  padding: 8px 10px;
  background: rgba(0, 0, 0, 0.3);
  border-radius: var(--radius-sm);
  border: 1px solid var(--color-border);
  font-size: 0.72rem;
  font-family: 'Consolas', 'Monaco', monospace;
  line-height: 1.5;
  overflow-x: auto;
  white-space: pre;
  color: var(--color-text);
  max-height: 300px;
  overflow-y: auto;
}

.inspector-alert {
  padding: 8px 10px;
  border-radius: var(--radius-md);
  border: 1px solid var(--color-border);
  margin-bottom: var(--spacing-md);
  font-size: 0.7rem;
  white-space: pre-wrap;
}

.inspector-alert.error {
  background: rgba(255, 107, 107, 0.08);
  border-color: rgba(255, 107, 107, 0.25);
  color: #ff6b6b;
}

.inspector-alert.success {
  background: rgba(64, 192, 87, 0.08);
  border-color: rgba(64, 192, 87, 0.25);
  color: #40c057;
}

.inspector-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.inspector-kv {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  font-size: 0.7rem;
}

.inspector-kv .k {
  color: var(--color-text-light);
  opacity: 0.8;
}

.inspector-kv .v {
  color: var(--color-text);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New', monospace;
  font-size: 0.65rem;
}

.inspector-field__label {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 0.65rem;
  font-weight: 600;
  color: var(--color-text-bright);
  margin-bottom: 5px;
}

.inspector-field__dirty {
  color: var(--color-accent);
  font-size: 1rem;
  line-height: 0;
}

.inspector-input,
.inspector-textarea,
.inspector-select {
  width: 100%;
  border: 1px solid var(--color-border);
  background: var(--color-bg);
  color: var(--color-text);
  border-radius: var(--radius-sm);
  padding: 6px 8px;
  font-size: 0.75rem;
}

.inspector-textarea {
  resize: vertical;
}

.inspector-textarea--template {
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', 'Courier New', monospace;
  font-size: 0.65rem;
  line-height: 1.35;
  white-space: pre;
}

.inspector-field__help {
  margin-top: 5px;
  color: var(--color-text-light);
  font-size: 0.62rem;
  line-height: 1.3;
}

.inspector-readonly {
  margin-top: 10px;
  background: var(--color-bg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-md);
  padding: 10px 12px;
}

.inspector-readonly__label {
  color: var(--color-text-light);
  font-size: 0.65rem;
  font-weight: 600;
  margin-bottom: 5px;
}

.inspector-readonly__pre {
  margin: 0;
  max-height: 200px;
  overflow: auto;
  font-size: 0.6rem;
  color: var(--color-text);
}

.inspector-readonly__section {
  margin-top: var(--spacing-md);
}

.inspector-readonly__section:first-child {
  margin-top: 0;
}

.inspector-readonly__item {
  padding: 4px 0;
  border-bottom: 1px solid var(--color-border);
}

.inspector-readonly__item:last-child {
  border-bottom: none;
}

.inspector-readonly__ref {
  color: var(--color-text-light);
  font-size: 0.7rem;
  margin-left: 4px;
}

.inspector-ui-preview {
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.ui-preview-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: var(--spacing-sm) var(--spacing-md);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-bg-tertiary);
}

.ui-preview-panel__title {
  display: flex;
  align-items: center;
  gap: var(--spacing-sm);
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.ui-preview-panel__actions {
  display: flex;
  gap: 4px;
}

.ui-preview-panel__btn {
  background: none;
  border: none;
  color: var(--color-text-light);
  cursor: pointer;
  padding: 4px;
  border-radius: var(--radius-sm);
  transition: all 0.15s ease;
}

.ui-preview-panel__btn:hover:not(:disabled) {
  background: var(--color-bg);
  color: var(--color-text);
}

.ui-preview-panel__btn:disabled {
  opacity: 0.6;
  /* `not-allowed` instead of `wait`: a disabled button is unavailable, not
     loading. The previous `wait` (hourglass cursor) made every disabled
     button look like it was mid-operation on hover. */
  cursor: not-allowed;
}

.ui-preview-panel__btn--copied {
  color: var(--color-success, #22c55e);
}

.ui-preview-panel__file-input {
  position: absolute;
  opacity: 0;
  width: 0;
  height: 0;
  pointer-events: none;
}

.ui-preview-panel__btn-loading {
  display: inline-block;
  min-width: 1rem;
}

.ui-preview-panel__info {
  padding: var(--spacing-sm) var(--spacing-md);
  border-bottom: 1px solid var(--color-border);
  background: var(--color-bg);
}

.ui-preview-panel__name {
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--color-text-bright);
  margin-bottom: 3px;
}

.ui-preview-panel__attached {
  font-size: 0.65rem;
  color: var(--color-text-light);
}

.ui-preview-panel__attached .label {
  opacity: 0.7;
}

.ui-preview-panel__attached .value {
  color: var(--color-accent);
  margin-left: 4px;
}

.ui-preview-panel__content {
  overflow: auto;
  padding: var(--spacing-md);
}

/* HTML | Figma mode toggle */
.preview-mode-toggle {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  margin-bottom: 10px;
  background: var(--color-bg-subtle, #f1f1f4);
  border-radius: 8px;
}
.preview-mode-toggle__btn {
  padding: 4px 16px;
  border: none;
  background: transparent;
  border-radius: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--color-text-muted, #888);
  cursor: pointer;
  transition: all 0.12s;
}
.preview-mode-toggle__btn.active {
  background: var(--color-surface, #fff);
  color: var(--color-command, #4a8cff);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.12);
}

/* Figma mode: read-only canvas stage + inline chat (fills available height) */
.ui-preview-figma {
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: calc(100vh - 260px);
  background: #1e1e1e;
  border-radius: var(--radius-md);
  overflow: hidden;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
}
.ui-preview-figma__stage {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
}

/* HTML mode: read-only render + bottom chat bar */
.ui-preview-html {
  background: #ffffff;
  border-radius: var(--radius-md);
  overflow: hidden;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
  display: flex;
  flex-direction: column;
}
.ui-preview-html__render {
  padding: 12px;
  position: relative;
  color: #212529;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
  font-size: 0.72rem;
  max-height: calc(100vh - 360px);
  overflow: auto;
}

/* AI 로 화면 수정 — 와이어프레임 틀 밖, 인스펙터 색으로 (틀 안 입력 칸과 헷갈리지 않게) */
.ai-edit {
  margin-top: 10px;
  padding: 8px 10px 10px;
  border: 1px dashed var(--color-command, #4a8cff);
  border-radius: var(--radius-md);
  background: rgba(74, 140, 255, 0.06);
}
.ai-edit__head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 6px;
}
.ai-edit__title {
  font-size: 12px;
  font-weight: 700;
  color: var(--color-text, #e6e6e6);
}
.ai-edit__hint {
  font-size: 11px;
  color: var(--color-text-light, #9aa0a6);
}
.preview-chat-bar {
  display: flex;
  gap: 6px;
}
.preview-chat-bar__input {
  flex: 1;
  padding: 6px 10px;
  border: 1px solid #ced4da;
  border-radius: 6px;
  font-size: 12px;
  color: #212529;
  background: #fff;
}
.preview-chat-bar__input:focus {
  outline: none;
  border-color: var(--color-command, #4a8cff);
}
.preview-chat-bar__send {
  padding: 6px 14px;
  border: none;
  border-radius: 6px;
  background: var(--color-command, #4a8cff);
  color: #fff;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.preview-chat-bar__send:disabled {
  opacity: 0.5;
  cursor: default;
}

.ui-preview-frame {
  background: #ffffff;
  border-radius: var(--radius-md);
  overflow: hidden;
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.2);
  min-width: max-content;
}

.ui-preview-frame__browser-bar {
  display: flex;
  align-items: center;
  gap: var(--spacing-md);
  padding: 8px 12px;
  background: #e9ecef;
  border-bottom: 1px solid #dee2e6;
}

.browser-dots {
  display: flex;
  gap: 6px;
}

.browser-dots span {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  background: #adb5bd;
}

.browser-dots span:first-child { background: #ff6b6b; }
.browser-dots span:nth-child(2) { background: #ffd43b; }
.browser-dots span:last-child { background: #69db7c; }

.browser-url {
  flex: 1;
  font-size: 0.6rem;
  color: #495057;
  background: #f8f9fa;
  padding: 3px 8px;
  border-radius: 4px;
}

.ui-preview-frame__body {
  padding: 12px;
  min-height: 180px;
  min-width: min-content;
  position: relative;
  color: #212529;
  font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
  font-size: 0.72rem;
}

.ui-preview-frame__overlay {
  position: absolute;
  inset: 0;
  z-index: 5;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  background: rgba(255, 255, 255, 0.85);
  backdrop-filter: blur(1px);
  border: 2px dashed rgba(34, 139, 230, 0.55);
  border-radius: 8px;
  color: #0b2e5a;
  font-weight: 700;
  letter-spacing: 0.2px;
}

.ui-preview-frame__overlay-text {
  font-size: 0.9rem;
}

.ui-preview-frame__spinner {
  width: 28px;
  height: 28px;
  border-radius: 999px;
  border: 3px solid rgba(34, 139, 230, 0.25);
  border-top-color: rgba(34, 139, 230, 0.95);
  animation: uiPreviewSpin 0.9s linear infinite;
}

@keyframes uiPreviewSpin {
  from { transform: rotate(0deg); }
  to { transform: rotate(360deg); }
}

.ui-preview-frame__body :deep(input),
.ui-preview-frame__body :deep(select),
.ui-preview-frame__body :deep(textarea) {
  display: block;
  width: 100%;
  padding: 6px 10px;
  margin-bottom: 10px;
  border: 2px dashed #adb5bd;
  border-radius: 4px;
  background: #f8f9fa;
  font-size: 0.72rem;
}

.ui-preview-frame__body :deep(button) {
  padding: 6px 12px;
  border: 2px dashed #228be6;
  border-radius: 4px;
  background: #e7f5ff;
  color: #1971c2;
  font-size: 0.72rem;
  cursor: pointer;
  margin: 3px;
}

.ui-preview-frame__body :deep(label) {
  display: block;
  font-size: 0.65rem;
  font-weight: 600;
  color: #495057;
  margin-bottom: 3px;
}

.ui-preview-frame__body :deep(h1) {
  color: #212529;
  margin-bottom: 10px;
  font-size: 1rem;
}

.ui-preview-frame__body :deep(h2) {
  color: #212529;
  margin-bottom: 8px;
  font-size: 0.9rem;
}

.ui-preview-frame__body :deep(h3) {
  color: #212529;
  margin-bottom: 6px;
  font-size: 0.8rem;
}

.ui-preview-frame__body :deep(.form-group) {
  margin-bottom: 12px;
}

.ui-preview-frame__body :deep(.btn-group) {
  display: flex;
  gap: 6px;
  margin-top: 12px;
}

.ui-preview-frame__body :deep(table) {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.7rem;
}

.ui-preview-frame__body :deep(th),
.ui-preview-frame__body :deep(td) {
  padding: 4px 6px;
  text-align: left;
  font-size: 0.68rem;
}

.ui-preview-frame__body :deep(th) {
  font-weight: 600;
}

.ui-preview-frame__body :deep(p) {
  font-size: 0.72rem;
  margin-bottom: 8px;
}

/* ── wf-* wireframe styles for v-html preview ── */
.ui-preview-frame__body :deep(.wf-root) {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans KR", sans-serif;
  font-size: 13px;
  color: #1f1f1f;
}
.ui-preview-frame__body :deep(.wf-root *) { box-sizing: border-box; }
.ui-preview-frame__body :deep(.wf-appbar) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 14px;
  background: #fff;
  border-bottom: 1px solid rgba(0,0,0,0.08);
}
.ui-preview-frame__body :deep(.wf-appbar__left) { display: flex; flex-direction: column; }
.ui-preview-frame__body :deep(.wf-appbar__right) { display: flex; gap: 8px; }
.ui-preview-frame__body :deep(.wf-title) { font-size: 14px; font-weight: 700; }
.ui-preview-frame__body :deep(.wf-subtitle) { font-size: 11px; color: #8c8c8c; margin-top: 2px; }
.ui-preview-frame__body :deep(.wf-actions) { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 8px; }
.ui-preview-frame__body :deep(.wf-main) { padding: 12px; display: grid; gap: 10px; }
.ui-preview-frame__body :deep(.wf-card) {
  background: #fff;
  border: 1px solid rgba(0,0,0,0.08);
  border-radius: 10px;
  overflow: hidden;
}
.ui-preview-frame__body :deep(.wf-card__header) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  border-bottom: 1px solid rgba(0,0,0,0.06);
  background: rgba(0,0,0,0.02);
}
.ui-preview-frame__body :deep(.wf-card__title) { font-weight: 700; font-size: 13px; }
.ui-preview-frame__body :deep(.wf-card__body) { padding: 12px; }
.ui-preview-frame__body :deep(.wf-grid) {
  display: grid;
  grid-template-columns: repeat(12, 1fr);
  gap: 10px;
}
.ui-preview-frame__body :deep(.wf-col-3) { grid-column: span 3; }
.ui-preview-frame__body :deep(.wf-col-4) { grid-column: span 4; }
.ui-preview-frame__body :deep(.wf-col-6) { grid-column: span 6; }
.ui-preview-frame__body :deep(.wf-col-8) { grid-column: span 8; }
.ui-preview-frame__body :deep(.wf-col-12) { grid-column: span 12; }
.ui-preview-frame__body :deep(.wf-btn) {
  appearance: none;
  border: 1px solid rgba(0,0,0,0.10);
  background: #fff;
  color: #1f1f1f;
  padding: 6px 10px;
  border-radius: 6px;
  font-size: 12px;
  cursor: pointer;
}
.ui-preview-frame__body :deep(.wf-btn--primary) {
  background: #1677FF;
  border-color: #1677FF;
  color: #fff;
}
.ui-preview-frame__body :deep(.wf-input) {
  width: 100%;
  padding: 6px 10px;
  border-radius: 6px;
  border: 1px solid rgba(0,0,0,0.10);
  background: #fff;
  font-size: 12px;
}
.ui-preview-frame__body :deep(.wf-label) {
  display: block;
  font-size: 11px;
  font-weight: 600;
  margin-bottom: 4px;
  color: #595959;
}
.ui-preview-frame__body :deep(.wf-badge) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 20px;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid rgba(0,0,0,0.10);
  color: #595959;
  font-size: 11px;
}
.ui-preview-frame__body :deep(.wf-chip) {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px dashed rgba(0,0,0,0.10);
  color: #595959;
  font-size: 11px;
}
.ui-preview-frame__body :deep(.wf-table) { width: 100%; border-collapse: collapse; }
.ui-preview-frame__body :deep(.wf-table th),
.ui-preview-frame__body :deep(.wf-table td) {
  padding: 8px 10px;
  border-bottom: 1px solid rgba(0,0,0,0.06);
  font-size: 11px;
  text-align: left;
}
.ui-preview-frame__body :deep(.wf-table th) {
  color: #595959;
  font-weight: 700;
  background: rgba(0,0,0,0.02);
}
.ui-preview-frame__body :deep(.wf-table__toolbar) {
  display: flex;
  gap: 8px;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.ui-preview-frame__body :deep(.wf-pagination) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-top: 8px;
  color: #595959;
  font-size: 11px;
}
.ui-preview-frame__body :deep(.wf-empty) {
  border: 1px dashed rgba(0,0,0,0.10);
  border-radius: 10px;
  padding: 12px;
  background: rgba(0,0,0,0.01);
}
.ui-preview-frame__body :deep(.wf-empty__title) { font-weight: 800; margin-bottom: 4px; }
.ui-preview-frame__body :deep(.wf-empty__desc) { color: #595959; font-size: 11px; }
.ui-preview-frame__body :deep(.wf-state) {
  border: 1px dashed rgba(0,0,0,0.10);
  border-radius: 8px;
  padding: 6px 10px;
  color: #595959;
  font-size: 11px;
  margin-top: 4px;
}
.ui-preview-frame__body :deep(.wf-state:empty) { display: none; }
.ui-preview-frame__body :deep(.wf-state--error) { border-color: #ff4d4f; }

.ui-preview-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  min-height: 260px;
  text-align: center;
  color: var(--color-text-light);
}

.ui-preview-empty p {
  margin: var(--spacing-md) 0;
  font-size: 0.75rem;
}

.ui-preview-empty__btn {
  padding: var(--spacing-sm) var(--spacing-md);
  background: var(--color-accent);
  color: white;
  border: none;
  border-radius: var(--radius-md);
  font-size: 0.7rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.ui-preview-empty__btn:hover {
  background: #1c7ed6;
  transform: translateY(-1px);
}

/* GWT Editor Section */
.inspector-gwt-section {
  margin-top: var(--spacing-md);
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--color-border);
}

/* Aggregate drill-down button */
.inspector-aggregate-detail {
  margin-top: var(--spacing-md);
  padding-top: var(--spacing-md);
  border-top: 1px solid var(--color-border);
}

.inspector-aggregate-detail__btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  width: 100%;
  padding: 10px 14px;
  background: rgba(252, 196, 25, 0.12);
  border: 1px solid rgba(252, 196, 25, 0.5);
  border-radius: var(--radius-sm, 6px);
  color: var(--color-text);
  font-size: 0.875rem;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.15s ease, border-color 0.15s ease;
}

.inspector-aggregate-detail__btn:hover {
  background: rgba(252, 196, 25, 0.22);
  border-color: var(--color-aggregate, #fcc419);
}

/* GWT Sets Container */
.inspector-gwt-sets {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.gwt-set-preview {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}

.gwt-set-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 4px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--color-border);
}

.gwt-set-number {
  font-size: 0.7rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.gwt-set-actions {
  display: flex;
  gap: 6px;
}

.inspector-gwt-empty {
  padding: 20px;
  text-align: center;
  background: var(--color-bg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-md);
}

.inspector-gwt-add-set {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--color-border);
}

.gwt-test-cases-count {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--color-border);
  text-align: center;
}

.gwt-test-cases-count-text {
  font-size: 0.65rem;
  color: var(--color-text-light);
}

.gwt-empty-message {
  font-size: 0.7rem;
  color: var(--color-text-light);
  margin-bottom: 12px;
}

/* GWT Detail Modal */
.gwt-detail-modal-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
}

.gwt-detail-modal {
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  width: 95%;
  max-width: 1200px;
  max-height: 90vh;
  display: flex;
  flex-direction: column;
  box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
}

.gwt-detail-modal__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--color-border);
}

.gwt-detail-modal__title {
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--color-text-bright);
  margin: 0;
}

.gwt-detail-modal__close {
  width: 32px;
  height: 32px;
  padding: 0;
  background: transparent;
  border: none;
  color: var(--color-text);
  font-size: 24px;
  line-height: 1;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-sm);
  transition: all 0.15s ease;
}

.gwt-detail-modal__close:hover {
  background: var(--color-bg-tertiary);
  color: var(--color-text-bright);
}

.gwt-detail-modal__content {
  flex: 1;
  overflow-y: auto;
  padding: 20px;
}

.gwt-description-header {
  padding: 16px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  margin-bottom: 20px;
}

.gwt-description__label {
  font-size: 0.85rem;
  font-weight: 600;
  color: var(--color-text-secondary);
  margin-bottom: 8px;
}

.gwt-description__text {
  font-size: 0.9rem;
  color: var(--color-text);
  line-height: 1.5;
}

.gwt-mapped-objects-header {
  padding: 16px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  margin-bottom: 20px;
}

.gwt-mapped-object {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
}

.gwt-mapped-object:last-child {
  margin-bottom: 0;
}

.gwt-mapped-object__label {
  font-size: 0.7rem;
  font-weight: 600;
  color: var(--color-text-bright);
  min-width: 60px;
}

.gwt-mapped-object__value {
  font-size: 0.75rem;
  color: var(--color-text);
}

.gwt-detail-sets {
  display: flex;
  flex-direction: column;
  gap: 20px;
}

.gwt-detail-set {
  padding: 16px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}

.gwt-detail-set__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 16px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--color-border);
}

.gwt-detail-set__title {
  font-size: 0.8rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.gwt-detail-set__remove {
  padding: 4px 8px;
  background: rgba(255, 107, 107, 0.1);
  border: 1px solid rgba(255, 107, 107, 0.3);
  border-radius: var(--radius-sm);
  color: #ff6b6b;
  font-size: 0.65rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.gwt-detail-set__remove:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.2);
  border-color: #ff6b6b;
}

/* Unified GWT Decision Table */
.gwt-unified-table {
  margin-top: 16px;
}

.gwt-decision-table {
  width: 100%;
  border-collapse: collapse;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  overflow: hidden;
}

.gwt-decision-table thead {
  background: var(--color-bg-tertiary);
}

.gwt-decision-table th {
  padding: 12px;
  text-align: left;
  font-size: 0.7rem;
  font-weight: 600;
  color: var(--color-text-bright);
  border-bottom: 2px solid var(--color-border);
}

.gwt-decision-table__row-header-col {
  width: 40px;
  min-width: 40px;
  text-align: center;
}

.gwt-decision-table__property-col {
  width: 150px;
  min-width: 150px;
  text-align: center;
}

.gwt-decision-table__value-col {
  width: 150px;
  min-width: 150px;
  padding: 8px;
}

.gwt-decision-table__action-col {
  width: 40px;
  min-width: 40px;
  text-align: center;
}

.gwt-decision-table__section-header {
  padding: 12px;
  text-align: center;
  border-right: 2px solid var(--color-border);
  background: var(--color-bg-tertiary);
}

.gwt-decision-table__section-header--given {
  background: rgba(92, 124, 250, 0.1);
  border-color: rgba(92, 124, 250, 0.3);
}

.gwt-decision-table__section-header--when {
  background: rgba(253, 126, 20, 0.1);
  border-color: rgba(253, 126, 20, 0.3);
}

.gwt-decision-table__section-header--then {
  background: rgba(253, 126, 20, 0.1);
  border-color: rgba(253, 126, 20, 0.3);
}

.gwt-decision-table__section-title {
  font-size: 0.75rem;
  font-weight: 700;
  color: var(--color-text-bright);
  margin-bottom: 4px;
}

.gwt-decision-table__section-subtitle {
  font-size: 0.65rem;
  color: var(--color-text-light);
  font-weight: normal;
}

.gwt-decision-table__property-col {
  padding: 8px 12px;
  font-size: 0.7rem;
  font-weight: 500;
  color: var(--color-text);
  background: var(--color-bg-tertiary);
  border-right: 1px solid var(--color-border);
  text-align: center;
}

.gwt-decision-table__row {
  border-bottom: 1px solid var(--color-border);
}

.gwt-decision-table__row:last-child {
  border-bottom: none;
}

.gwt-decision-table__row:hover {
  background: var(--color-bg-tertiary);
}

.gwt-decision-table__row-header-cell {
  padding: 10px 8px;
  font-size: 0.7rem;
  font-weight: 600;
  color: var(--color-text-light);
  background: var(--color-bg-tertiary);
  border-right: 1px solid var(--color-border);
  text-align: center;
}

.gwt-decision-table__value-cell {
  padding: 8px 12px;
}

.gwt-decision-table__input {
  width: 100%;
  padding: 6px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.7rem;
  transition: border-color 0.15s ease;
  text-align: left;
}

.gwt-decision-table__input::placeholder {
  color: var(--color-text-light);
  font-style: italic;
}

.gwt-decision-table__input:focus {
  outline: none;
  border-color: var(--color-accent);
}

.gwt-decision-table__input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.gwt-decision-table__textarea {
  min-height: 60px;
  resize: vertical;
  font-family: 'Monaco', 'Menlo', 'Ubuntu Mono', 'Consolas', 'source-code-pro', monospace;
  font-size: 0.7rem;
  line-height: 1.4;
}

.gwt-vo-editor-wrapper {
  position: relative;
  display: flex;
  align-items: flex-start;
  gap: 4px;
}

.gwt-vo-editor-wrapper .gwt-decision-table__textarea {
  flex: 1;
  min-height: 50px;
}

.gwt-vo-editor-btn {
  flex-shrink: 0;
  padding: 4px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.7rem;
  cursor: pointer;
  transition: all 0.15s ease;
  white-space: nowrap;
}

.gwt-vo-editor-btn:hover:not(:disabled) {
  background: var(--color-bg-tertiary);
  border-color: var(--color-accent);
  color: var(--color-accent);
}

.gwt-vo-editor-btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

/* ValueObject Editor Modal */
.vo-editor-modal-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 1000;
}

.vo-editor-modal {
  background: var(--color-bg);
  border-radius: var(--radius-md);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.3);
  width: 90%;
  max-width: 600px;
  max-height: 80vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

.vo-editor-modal__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--color-border);
  background: var(--color-bg-secondary);
}

.vo-editor-modal__title {
  font-size: 0.9rem;
  font-weight: 600;
  color: var(--color-text-bright);
  margin: 0;
}

.vo-editor-modal__close {
  background: transparent;
  border: none;
  color: var(--color-text-light);
  font-size: 24px;
  line-height: 1;
  cursor: pointer;
  padding: 0;
  width: 24px;
  height: 24px;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: color 0.15s ease;
}

.vo-editor-modal__close:hover {
  color: var(--color-text);
}

.vo-editor-modal__content {
  padding: 20px;
  overflow-y: auto;
  flex: 1;
}

.vo-editor-modal__footer {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 16px 20px;
  border-top: 1px solid var(--color-border);
  background: var(--color-bg-secondary);
}

.vo-editor-modal__btn {
  padding: 8px 16px;
  border-radius: var(--radius-sm);
  font-size: 0.75rem;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.15s ease;
  border: 1px solid var(--color-border);
}

.vo-editor-modal__btn--cancel {
  background: var(--color-bg);
  color: var(--color-text);
}

.vo-editor-modal__btn--cancel:hover:not(:disabled) {
  background: var(--color-bg-tertiary);
  border-color: var(--color-text-light);
}

.vo-editor-modal__btn--save {
  background: var(--color-accent);
  color: white;
  border-color: var(--color-accent);
}

.vo-editor-modal__btn--save:hover:not(:disabled) {
  background: var(--color-accent-dark);
  border-color: var(--color-accent-dark);
}

.vo-editor-modal__btn:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.vo-editor-empty {
  padding: 40px 20px;
  text-align: center;
  color: var(--color-text-light);
}

.vo-editor-fields {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.vo-editor-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.vo-editor-field__label {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 0.75rem;
  font-weight: 500;
  color: var(--color-text-bright);
}

.vo-editor-field__name {
  font-weight: 600;
}

.vo-editor-field__type {
  font-size: 0.7rem;
  color: var(--color-text-light);
  font-weight: normal;
  padding: 2px 6px;
  background: var(--color-bg-tertiary);
  border-radius: var(--radius-sm);
}

.vo-editor-field__input {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  background: var(--color-bg);
  color: var(--color-text);
  font-size: 0.75rem;
  transition: border-color 0.15s ease;
}

.vo-editor-field__input:focus {
  outline: none;
  border-color: var(--color-accent);
}

.vo-editor-field__input:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}

.vo-editor-field__input[type="checkbox"] {
  width: auto;
  cursor: pointer;
}

.gwt-decision-table__empty {
  color: var(--color-text-light);
  font-size: 0.7rem;
  font-style: italic;
}

.gwt-decision-table__action-cell {
  padding: 8px;
  text-align: center;
}

.gwt-decision-table__remove {
  width: 28px;
  height: 28px;
  padding: 0;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-light);
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: all 0.15s ease;
}

.gwt-decision-table__remove:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.1);
  border-color: rgba(255, 107, 107, 0.3);
  color: #ff6b6b;
}

.gwt-decision-table__add {
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--color-border);
}

.gwt-decision-table__add-btn {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 8px 12px;
  background: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.7rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.gwt-decision-table__add-btn:hover:not(:disabled) {
  background: var(--color-bg);
  border-color: var(--color-accent);
  color: var(--color-accent);
}

.gwt-empty-state {
  padding: 40px 20px;
  text-align: center;
  background: var(--color-bg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-md);
}

.gwt-empty-message {
  font-size: 0.75rem;
  color: var(--color-text-light);
  margin-bottom: 16px;
}

.gwt-field-values-table__header {
  display: grid;
  grid-template-columns: 1fr 2fr 32px;
  gap: 8px;
  padding: 8px;
  background: var(--color-bg-tertiary);
  border-radius: var(--radius-sm);
  font-size: 0.65rem;
  font-weight: 600;
  color: var(--color-text-light);
}

.gwt-field-values-table__row {
  display: grid;
  grid-template-columns: 1fr 2fr 32px;
  gap: 8px;
  align-items: center;
}

.gwt-field-values-table__field {
  font-size: 0.7rem;
  color: var(--color-text);
  font-weight: 500;
}

.gwt-field-values-table__input {
  padding: 6px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.7rem;
}

.gwt-field-values-table__input:focus {
  outline: none;
  border-color: var(--color-accent);
}

.gwt-field-values-table__remove {
  width: 24px;
  height: 24px;
  padding: 0;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-light);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: all 0.15s ease;
}

.gwt-field-values-table__remove:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.1);
  border-color: rgba(255, 107, 107, 0.3);
  color: #ff6b6b;
}

.gwt-field-values-table__add {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--color-border);
}

.gwt-field-values-table__add-btn {
  padding: 6px 12px;
  background: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.7rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.gwt-field-values-table__add-btn:hover:not(:disabled) {
  background: var(--color-bg);
  border-color: var(--color-accent);
}

.gwt-detail-add-set {
  margin-top: 20px;
  padding-top: 20px;
  border-top: 1px solid var(--color-border);
}

.gwt-detail-modal__footer {
  padding: 16px 20px;
  border-top: 1px solid var(--color-border);
  display: flex;
  align-items: center;
  justify-content: space-between;
}

/* Layout toggle (table <-> card) */
.gwt-layout-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
}

.gwt-layout-toggle__label {
  font-size: 0.72rem;
  color: var(--color-text-secondary);
  margin-right: 2px;
}

.gwt-layout-toggle__btn {
  padding: 4px 12px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.75rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.gwt-layout-toggle__btn:hover {
  background: var(--color-bg-tertiary);
}

.gwt-layout-toggle__btn--active {
  background: var(--color-accent, #5b8cff);
  border-color: var(--color-accent, #5b8cff);
  color: #fff;
}

.gwt-layout-toggle__btn--active:hover {
  background: var(--color-accent, #5b8cff);
}

/* ============ GWT Card Layout ============ */
.gwt-card-list {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.gwt-card {
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
  padding: 14px 16px;
}

.gwt-card__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 10px;
}

.gwt-card__index {
  font-size: 0.82rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.gwt-card__remove {
  padding: 3px 10px;
  background: rgba(255, 107, 107, 0.1);
  border: 1px solid rgba(255, 107, 107, 0.3);
  border-radius: var(--radius-sm);
  color: #ff6b6b;
  font-size: 0.7rem;
  cursor: pointer;
}

.gwt-card__remove:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.2);
}

.gwt-card__remove:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.gwt-card__nl {
  display: flex;
  gap: 8px;
  align-items: stretch;
  margin-bottom: 6px;
}

.gwt-card__nl-input {
  flex: 1;
  padding: 6px 8px;
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-bright);
  font-size: 0.78rem;
  resize: vertical;
  box-sizing: border-box;
}

.gwt-card__nl-input:focus {
  outline: none;
  border-color: var(--color-accent, #5b8cff);
}

.gwt-card__nl-btn {
  flex-shrink: 0;
  padding: 0 14px;
  background: var(--color-accent, #5b8cff);
  border: 1px solid var(--color-accent, #5b8cff);
  border-radius: var(--radius-sm);
  color: #fff;
  font-size: 0.75rem;
  cursor: pointer;
  white-space: nowrap;
}

.gwt-card__nl-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.gwt-card__nl-error {
  font-size: 0.72rem;
  color: #ff6b6b;
  margin-bottom: 8px;
}

.gwt-card__nl-notice {
  font-size: 0.72rem;
  color: var(--color-accent, #5b8cff);
  margin-bottom: 8px;
}

.gwt-card__nl-suggest {
  margin-bottom: 10px;
  padding: 10px 12px;
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-accent, #5b8cff);
  border-radius: var(--radius-sm);
}

.gwt-card__nl-suggest-msg {
  margin: 0 0 6px;
  font-size: 0.74rem;
  color: var(--color-text-bright);
}

.gwt-card__nl-suggest-scenario {
  margin: 0 0 10px;
  font-size: 0.78rem;
  font-weight: 600;
  color: var(--color-accent, #5b8cff);
  line-height: 1.5;
}

.gwt-card__nl-suggest-actions {
  display: flex;
  gap: 8px;
}

.gwt-card__nl-suggest-btn {
  padding: 4px 16px;
  border-radius: var(--radius-sm);
  font-size: 0.75rem;
  cursor: pointer;
}

.gwt-card__nl-suggest-btn--yes {
  background: var(--color-accent, #5b8cff);
  border: 1px solid var(--color-accent, #5b8cff);
  color: #fff;
}

.gwt-card__nl-suggest-btn--no {
  background: transparent;
  border: 1px solid var(--color-border);
  color: var(--color-text);
}

.gwt-card__nl-suggest-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.gwt-card__sections {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
  margin-top: 8px;
}

.gwt-card__section {
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-left-width: 3px;
  border-radius: var(--radius-sm);
  padding: 10px;
}

.gwt-card__section--given {
  border-left-color: #4dabf7;
}

.gwt-card__section--when {
  border-left-color: #ffd43b;
}

.gwt-card__section--then {
  border-left-color: #69db7c;
}

.gwt-card__section-head {
  display: flex;
  flex-direction: column;
  gap: 1px;
  margin-bottom: 8px;
}

.gwt-card__section-title {
  font-size: 0.78rem;
  font-weight: 700;
  color: var(--color-text-bright);
}

.gwt-card__section-subtitle {
  font-size: 0.68rem;
  color: var(--color-text-secondary);
}

.gwt-card__empty {
  font-size: 0.7rem;
  color: var(--color-text-secondary);
  font-style: italic;
  padding: 4px 0;
}

.gwt-card__field {
  margin-bottom: 8px;
}

.gwt-card__field-label {
  display: block;
  font-size: 0.72rem;
  color: var(--color-text);
  margin-bottom: 3px;
}

.gwt-card__field-control {
  display: flex;
  gap: 4px;
  align-items: flex-start;
}

.gwt-card__field-control > :first-child {
  flex: 1;
  min-width: 0;
}

.gwt-card__field-remove {
  flex-shrink: 0;
  width: 22px;
  height: 26px;
  padding: 0;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-secondary);
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
}

.gwt-card__field-remove:hover:not(:disabled) {
  color: #ff6b6b;
  border-color: #ff6b6b;
}

.gwt-card__add-prop {
  position: relative;
  margin-top: 4px;
}

.gwt-card__add-prop-btn {
  width: 100%;
  padding: 4px 8px;
  background: transparent;
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-secondary);
  font-size: 0.72rem;
  cursor: pointer;
}

.gwt-card__add-prop-btn:hover:not(:disabled) {
  border-color: var(--color-accent, #5b8cff);
  color: var(--color-text-bright);
}

.gwt-card__add-prop-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}

.gwt-card__picker {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  right: 0;
  z-index: 10;
  max-height: 200px;
  overflow-y: auto;
  background: var(--color-bg-secondary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
}

.gwt-card__picker-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 6px 10px;
  background: transparent;
  border: none;
  color: var(--color-text);
  font-size: 0.74rem;
  text-align: left;
  cursor: pointer;
}

.gwt-card__picker-item:hover {
  background: var(--color-bg-tertiary);
}

.gwt-card__picker-name {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
}

.gwt-card__picker-type {
  font-size: 0.64rem;
  color: var(--color-text-secondary);
}

.gwt-card__src-badge {
  flex-shrink: 0;
  padding: 1px 5px;
  background: rgba(105, 219, 124, 0.15);
  border: 1px solid rgba(105, 219, 124, 0.4);
  border-radius: 8px;
  color: #69db7c;
  font-size: 0.6rem;
  font-weight: 600;
}

/* GWT Preview (Simple Display) */
.inspector-gwt-preview {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}

.gwt-preview-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 0.7rem;
}

.gwt-preview-label {
  font-weight: 600;
  color: var(--color-text-bright);
  min-width: 50px;
  flex-shrink: 0;
}

.gwt-preview-value {
  color: var(--color-text);
  flex: 1;
  word-break: break-word;
}

.gwt-preview-actions {
  display: flex;
  gap: 6px;
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--color-border);
}

.inspector-section__btn--danger {
  background: rgba(255, 107, 107, 0.1);
  border-color: rgba(255, 107, 107, 0.3);
  color: #ff6b6b;
}

.inspector-section__btn--danger:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.2);
  border-color: #ff6b6b;
}

.inspector-section__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--spacing-sm);
}

.inspector-section__title {
  font-size: 0.75rem;
  font-weight: 600;
  color: var(--color-text-bright);
  margin: 0;
}

.inspector-section__btn {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 4px 8px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text);
  font-size: 0.65rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.inspector-section__btn:hover:not(:disabled) {
  background: var(--color-bg-tertiary);
  border-color: var(--color-accent);
}

.inspector-section__btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.inspector-gwt-editor {
  display: flex;
  flex-direction: column;
  gap: var(--spacing-md);
}

.gwt-field {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 10px;
  background: var(--color-bg);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-md);
}

.gwt-field__label {
  display: flex;
  align-items: center;
  gap: 5px;
  font-size: 0.65rem;
  font-weight: 600;
  color: var(--color-text-bright);
}

.gwt-field__actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 4px;
}

.gwt-field__btn {
  padding: 4px 8px;
  background: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-light);
  font-size: 0.65rem;
  cursor: pointer;
  transition: all 0.15s ease;
}

.gwt-field__btn:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.1);
  border-color: rgba(255, 107, 107, 0.3);
  color: #ff6b6b;
}

.gwt-field__btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.gwt-field-values {
  margin-top: 8px;
  padding: 8px;
  background: var(--color-bg-tertiary);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
}

.gwt-field-values__label {
  display: block;
  font-size: 0.65rem;
  font-weight: 600;
  color: var(--color-text-light);
  margin-bottom: 6px;
}

.gwt-field-value-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 6px;
}

.gwt-field-value-key {
  flex: 1;
  min-width: 0;
  font-size: 0.7rem;
}

.gwt-field-value-separator {
  color: var(--color-text-light);
  font-size: 0.7rem;
  flex-shrink: 0;
}

.gwt-field-value-value {
  flex: 1;
  min-width: 0;
  font-size: 0.7rem;
}

.gwt-field-value-remove {
  flex-shrink: 0;
  width: 24px;
  height: 24px;
  padding: 0;
  background: transparent;
  border: 1px solid var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-light);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
  transition: all 0.15s ease;
  display: flex;
  align-items: center;
  justify-content: center;
}

.gwt-field-value-remove:hover:not(:disabled) {
  background: rgba(255, 107, 107, 0.1);
  border-color: rgba(255, 107, 107, 0.3);
  color: #ff6b6b;
}

.gwt-field-value-remove:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

.gwt-field-value-add {
  width: 100%;
  padding: 6px 8px;
  background: var(--color-bg);
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-sm);
  color: var(--color-text-light);
  font-size: 0.65rem;
  cursor: pointer;
  transition: all 0.15s ease;
  margin-top: 4px;
}

.gwt-field-value-add:hover:not(:disabled) {
  background: var(--color-bg-tertiary);
  border-color: var(--color-accent);
  color: var(--color-accent);
}

.gwt-field-value-add:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ── Figma Export Button ──
   같은 줄의 다른 아이콘 버튼들은 평소 배경이 없고 hover 에서만 칠해진다.
   여기만 `background: #1e1e1e` 로 항상 칠해져 있어서, 손을 올리지도 않았는데
   혼자 눌린 것처럼 보였다. 쉴 때는 형제들과 같게 두고 **hover 에서만**
   Figma 색을 쓴다. `border-color` 는 base 가 `border: none` 이라 무의미했다. */
.ui-preview-panel__btn--figma:hover:not(:disabled) {
  background: #1e1e1e;
  color: #fff;
}
.ui-preview-panel__btn--figma.ui-preview-panel__btn--copied {
  background: #0d9;
  color: #fff;
}
.ui-preview-panel__btn--figma:disabled {
  opacity: 0.4;
}

@keyframes figma-spin {
  to { transform: rotate(360deg); }
}
.ui-preview-panel__btn-spin {
  animation: figma-spin 0.8s linear infinite;
}

/* ── Figma Schema Capture Modal ── */
.figma-schema-modal__backdrop {
  position: fixed;
  inset: 0;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  z-index: 9999;
}
.figma-schema-modal {
  background: var(--color-bg);
  border-radius: 12px;
  width: 480px;
  max-width: 90vw;
  box-shadow: 0 20px 60px rgba(0, 0, 0, 0.3);
  overflow: hidden;
}
.figma-schema-modal__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--color-border, #e5e5e5);
}
.figma-schema-modal__header h3 {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}
.figma-schema-modal__close {
  background: none;
  border: none;
  font-size: 22px;
  cursor: pointer;
  color: var(--color-text-secondary, #666);
  padding: 0 4px;
  line-height: 1;
}
.figma-schema-modal__body {
  padding: 20px;
}
.figma-schema-modal__body p {
  margin: 0 0 12px;
  font-size: 14px;
  color: var(--color-text-secondary, #666);
}
.figma-schema-modal__body ol {
  margin: 0 0 16px;
  padding-left: 20px;
  font-size: 13px;
  color: var(--color-text-secondary, #666);
  line-height: 1.8;
}
.figma-schema-modal__body kbd {
  background: var(--color-bg-tertiary, #f0f0f0);
  border: 1px solid var(--color-border, #ddd);
  border-radius: 4px;
  padding: 1px 5px;
  font-size: 12px;
  font-family: inherit;
}
.figma-schema-modal__paste-area {
  border: 2px dashed var(--color-border, #d9d9d9);
  border-radius: 8px;
  padding: 24px;
  text-align: center;
  font-size: 14px;
  color: var(--color-text-secondary, #999);
  cursor: text;
  min-height: 80px;
  display: flex;
  align-items: center;
  justify-content: center;
  transition: border-color 0.2s;
  outline: none;
}
.figma-schema-modal__paste-area:focus {
  border-color: var(--color-accent, #1890ff);
  color: var(--color-text-primary, #333);
}

/* ── OpenPencil Design Editor tab ── */
.inspector-design-editor {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-height: 0;
  height: calc(100vh - 180px);
}
.inspector-design-editor__content {
  flex: 1;
  border-radius: 6px;
  overflow: hidden;
  border: 1px solid var(--color-border, #e8e8e8);
  min-height: 0;
}
.inspector-design-editor__loading {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 300px;
  color: #888;
  font-size: 12px;
}
.inspector-design-editor__empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  flex: 1;
  color: #888;
  font-size: 12px;
  text-align: center;
  gap: 4px;
  position: relative;
}
.inspector-design-editor__generating {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  flex: 1;
  gap: 12px;
  color: #7cb3ff;
  font-size: 13px;
}
/* AI generation layout: status bar on top, chat panel filling remaining space */
.inspector-design-ai-layout {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
}
.inspector-design-ai-layout__status {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  background: #2a3a4a;
  color: #7cb3ff;
  font-size: 12px;
  border-bottom: 1px solid #334;
  flex-shrink: 0;
}
.inspector-design-ai-layout__chat {
  flex: 1;
  min-height: 0;
  overflow: auto;
  background: #1e1e1e;
}

/* ── Open in Editor button ── */
.ui-preview-frame__open-editor {
  margin-left: auto;
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: none;
  background: transparent;
  color: #999;
  cursor: pointer;
  border-radius: 4px;
}
.ui-preview-frame__open-editor:hover {
  background: rgba(255,255,255,0.1);
  color: #fff;
}

/* ── Full Page Editor overlay ── */
.full-page-editor-overlay {
  position: fixed;
  top: 0;
  left: 0;
  right: 0;
  bottom: 0;
  z-index: 9999;
  display: flex;
  flex-direction: column;
  background: #1e1e1e;
}
.full-page-editor-overlay__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 16px;
  background: #2a2a2a;
  color: #e0e0e0;
  font-size: 13px;
  border-bottom: 1px solid #444;
}
.full-page-editor-overlay__close {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border: none;
  background: transparent;
  color: #999;
  cursor: pointer;
  border-radius: 4px;
}
.full-page-editor-overlay__close:hover {
  background: #444;
  color: #fff;
}
.full-page-editor-overlay__body {
  flex: 1;
  overflow: hidden;
}

/* ── AI generation mode selector ── */
.ui-preview-empty__gen-group {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
}
.ui-preview-empty__mode-select {
  font-size: 11px;
  padding: 2px 6px;
  border: 1px solid var(--color-border, #d9d9d9);
  border-radius: 4px;
  background: var(--color-bg-elevated, #fff);
  color: var(--color-text-secondary, #666);
  cursor: pointer;
}

/* ── AI Chat panel (OpenPencil) ── */
.inspector-ai-chat-panel {
  display: flex;
  flex-direction: column;
  border: 1px solid var(--color-border, #e8e8e8);
  border-radius: 6px;
  overflow: hidden;
  margin-top: 8px;
  max-height: 500px;
}
.inspector-ai-chat-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 6px 10px;
  background: #2a2a2a;
  color: #e0e0e0;
  font-size: 12px;
}
.inspector-ai-chat-panel__close {
  display: flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: none;
  background: transparent;
  color: #999;
  cursor: pointer;
  border-radius: 4px;
}
.inspector-ai-chat-panel__close:hover {
  background: #444;
  color: #fff;
}
.inspector-ai-chat-panel__body {
  flex: 1;
  overflow: hidden;
  min-height: 300px;
}

/* ── Convert to design bar ── */
.ui-preview-frame__convert-bar {
  padding: 8px;
  border-top: 1px solid var(--color-border, #e8e8e8);
  background: var(--color-bg-elevated, #fafafa);
}
.ui-preview-frame__convert-btn {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  padding: 8px 12px;
  border: 1px dashed var(--color-accent, #1890ff);
  border-radius: 6px;
  background: transparent;
  color: var(--color-accent, #1890ff);
  font-size: 12px;
  cursor: pointer;
  transition: all 0.15s;
}
.ui-preview-frame__convert-btn:hover:not(:disabled) {
  background: rgba(24, 144, 255, 0.06);
  border-style: solid;
}
.ui-preview-frame__convert-btn:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ── Convert panel (AI generating) ── */
.ui-preview-convert-panel {
  margin-top: 8px;
  border: 1px solid #334;
  border-radius: 6px;
  overflow: hidden;
  background: #1e1e1e;
}
.ui-preview-convert-panel__header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  background: #2a3a4a;
  color: #7cb3ff;
  font-size: 12px;
}
.ui-preview-convert-panel__spinner {
  width: 14px;
  height: 14px;
  border: 2px solid #334;
  border-top-color: #7cb3ff;
  border-radius: 50%;
  animation: convert-spin 0.8s linear infinite;
  flex-shrink: 0;
}
@keyframes convert-spin {
  to { transform: rotate(360deg); }
}
.ui-preview-convert-panel__cancel {
  margin-left: auto;
  padding: 2px 8px;
  border: 1px solid #555;
  border-radius: 4px;
  background: transparent;
  color: #aaa;
  font-size: 11px;
  cursor: pointer;
}
.ui-preview-convert-panel__cancel:hover {
  background: #333;
  color: #fff;
}
.ui-preview-convert-panel__body {
  max-height: 400px;
  overflow: hidden;
}

/* UserStory branch (spec 019-userstory-properties-panel) */
.inspector-userstory-section {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.inspector-userstory-criteria {
  margin-top: 8px;
  padding-top: 12px;
  border-top: 1px solid var(--color-border, #e5e7eb);
}
.inspector-userstory-criteria__edited-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 6px;
  font-size: 10px;
  border-radius: 8px;
  background: #fde68a;
  color: #92400e;
  vertical-align: middle;
}
.inspector-userstory-criteria__empty {
  padding: 8px 0;
  color: var(--color-text-light, #6b7280);
  font-size: 13px;
  font-style: italic;
}
.inspector-userstory-criteria__row {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin-bottom: 6px;
}
.inspector-userstory-criteria__index {
  flex-shrink: 0;
  padding-top: 8px;
  font-size: 12px;
  color: var(--color-text-light, #6b7280);
  min-width: 22px;
}
.inspector-userstory-criteria__input {
  flex: 1;
  min-width: 0;
}
.inspector-userstory-criteria__row-actions {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.inspector-userstory-criteria__btn {
  width: 22px;
  height: 22px;
  font-size: 11px;
  padding: 0;
  border: 1px solid var(--color-border, #e5e7eb);
  background: var(--color-bg, #fff);
  cursor: pointer;
  border-radius: 3px;
}
.inspector-userstory-criteria__btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.inspector-userstory-criteria__btn--danger:hover:not(:disabled) {
  background: #fee2e2;
  border-color: #fca5a5;
  color: #b91c1c;
}
.inspector-userstory-criteria__add {
  margin-top: 4px;
  padding: 6px 12px;
  border: 1px dashed var(--color-border, #cbd5e1);
  background: transparent;
  color: var(--color-text, #374151);
  cursor: pointer;
  border-radius: 4px;
  font-size: 13px;
}
.inspector-userstory-criteria__add:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
.inspector-userstory-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 8px;
}
.inspector-userstory-message {
  font-size: 13px;
  margin-top: 6px;
  padding: 6px 10px;
  border-radius: 4px;
}
.inspector-userstory-message--error {
  background: #fee2e2;
  color: #991b1b;
}
.inspector-userstory-message--success {
  background: #d1fae5;
  color: #065f46;
}

/* 029 — ImplementationFile source viewer (drilled-down from Aggregate/etc.) */
/* The default panel body padding gets in the way of an edge-to-edge editor —
   when the body holds an impl-file viewer we strip padding and let it expand. */
.inspector-panel__body:has(.inspector-impl-file) {
  padding: 0;
  overflow: hidden;
}
.inspector-impl-file {
  display: flex;
  flex-direction: column;
  height: 100%;
  padding: 0;
  gap: 0;
}
.inspector-impl-file__header {
  padding: 10px 14px 8px;
  border-bottom: 1px solid var(--color-border, #2f3242);
  background: var(--color-bg-secondary);
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex-shrink: 0;
}
.inspector-impl-file__parent {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--color-text, #c0caf5);
}
.inspector-impl-file__chip {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 3px;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  background: rgba(122, 162, 247, 0.18);
  color: #7aa2f7;
}
.inspector-impl-file__chip--command {
  background: rgba(187, 154, 247, 0.18);
  color: #bb9af7;
}
.inspector-impl-file__chip--event {
  background: rgba(255, 158, 100, 0.18);
  color: #ff9e64;
}
.inspector-impl-file__chip--readmodel {
  background: rgba(115, 218, 202, 0.18);
  color: #73daca;
}
.inspector-impl-file__parent-name {
  font-weight: 600;
}
.inspector-impl-file__path {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  color: var(--color-text-light, #9aa5ce);
  display: flex;
  align-items: center;
  gap: 8px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.inspector-impl-file__role {
  padding: 0 5px;
  border-radius: 3px;
  font-size: 10px;
  background: rgba(255, 255, 255, 0.06);
  color: var(--color-text-light, #9aa5ce);
}
.inspector-impl-file__warning {
  padding: 16px;
  font-size: 12px;
  color: #f7768e;
}
.inspector-impl-file__editor {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}
</style>

<style>
/* Floating Figma sync toast — unscoped so the Teleport target (body) renders
   correctly. Fixed to viewport, top-right, above everything else. */
.figma-sync-toast {
  position: fixed;
  top: 20px;
  right: 20px;
  z-index: 10000;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 18px;
  border-radius: 8px;
  font-size: 13px;
  font-weight: 600;
  color: #fff;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.18);
  pointer-events: none;
  max-width: 420px;
}
.figma-sync-toast--pushing { background: #f59e0b; }
.figma-sync-toast--success { background: #16a34a; }
.figma-sync-toast--saved   { background: #16a34a; }
.figma-sync-toast--error   { background: #dc2626; }

.figma-sync-toast__spin {
  animation: figma-toast-spin 0.9s linear infinite;
}
@keyframes figma-toast-spin {
  to { transform: rotate(360deg); }
}

.figma-toast-enter-active,
.figma-toast-leave-active {
  transition: opacity 0.2s ease, transform 0.2s ease;
}
.figma-toast-enter-from,
.figma-toast-leave-to {
  opacity: 0;
  transform: translateY(-12px);
}
</style>


