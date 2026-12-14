/**
 * 고객 확장 값 — 합치기 · 실행 중 불러오기의 **순수 로직**(별칭 `@customer` 를 쓰지 않아 단위 시험이 돈다).
 *
 * 확장이 화면에 들어오는 길은 둘이다.
 *  1. 빌드 때 — `VITE_CUSTOMER` → vite 별칭 `@customer`(`customer.js` 가 import). 데스크톱 판 · 개발.
 *  2. 실행 중(2026-12-09) — web 컨테이너가 뜰 때 `16-robo-ext.envsh` 가 `/robo-runtime.json` 을 쓰고
 *     확장 묶음의 `frontend/` 를 `/ext/` 로 낸다. 화면은 앱을 띄우기 **전에** 그 JSON 을 읽고,
 *     고객이 있으면 `/ext/index.js` 를 `import()` 해 빌드 때 값 위에 합친다.
 *     인터넷이 필요 없다 — 묶음은 서버 폴더에 있고 같은 출처(nginx)가 낸다.
 *
 * 실행 중 고객을 골랐는데 확장을 못 읽으면 **기본판으로 조용히 뜨지 않는다**(백엔드 `api/extensions.py` 와 같음).
 */

export const DEFAULTS = Object.freeze({
  id: 'default',
  shell: {
    // 상단 탭에서 감출 것(예: 사내망에 claude CLI 가 없어 Proposals·Code 를 감춘다).
    hiddenTabs: [],
    // 처음 열 탭. null 이면 셸 기본.
    startTab: null,
  },
  features: {
    // Proposal 생애주기 화면(spec 039~042).
    proposals: true,
    // 헌장(Constitution) 진입점 — Proposals 를 따라간다(헌장을 읽는 것이 Proposal 뿐).
    constitution: null,
    // 템플릿 탭(템플릿 기반 코드 생성, ENT-GEN-001) — 고객 전용 기능(2026-12-01 사용자). 기본 판에서는 숨긴다.
    templates: false,
  },
  legacy: {
    // 'auto' = 데스크톱이 고른 폴더가 있으면 경로 모드, 없으면 업로드 · 'upload' = 늘 폴더 업로드.
    sourceMode: 'auto',
    // 레거시 메뉴에서 감출 분석기 기능 id(upload · datasources · graph · schema). 분석기에도 넘겨
    // 그 기능에 기대는 버튼까지 숨긴다(예: 'datasources' — 데이터 소스 연결을 안 쓰는 판).
    hiddenFeatures: [],
  },
  projects: {
    // 새 프로젝트에 대상 폴더(Proposals·Code 의 작업 경로)를 받나.
    requireRoot: true,
  },
  deliverables: {
    // 내보내기 형식 허용 목록. null 이면 코어가 아는 형식 전부.
    formats: null,
    // 산출물 파일 이름 틀. null 이면 코어 기본 이름(`{baseName}-YYYY-MM-DD.{ext}`).
    // 칸: {project} {kind} {yyyyMMdd} {HHmmss} — 현지 시각. 확장자는 코어가 붙인다.
    fileNameTemplate: null,
    // 정본화 결과를 사용자에게 말할 때 'ECM 등록' 을 말하나. false 면 일반 문구('정본화').
    ecm: false,
  },
  ai: {
    // AI 게이트웨이를 화면에서 부르는 이름(설정 > AI 호출 경로 · 생성 모델).
    gatewayName: 'AI 게이트웨이',
  },
  templates: {
    // 템플릿 탭이 처음 고를 묶음 이름. null 이면 서버가 주는 첫 묶음.
    defaultSet: null,
    // 템플릿 탭 빈 화면의 설명.
    description: '이벤트 스토밍 요소로 Java 프로젝트를 생성합니다.',
    // 생성 패키지 표시의 앞부분(`<prefix>.<serviceId>.<boundedContext>`).
    packagePrefix: 'com.example',
  },
  // 고객 화면 조각(웹 컴포넌트) — `<ExtSlot name="…">` 자리에 끼운다. 실행 중 불러온 확장만 쓴다.
  //   [{ slot: 'login.footer', tag: 'acme-login-note', module: './elements/login-note.js' }]
  //   module 은 확장 index.js 기준 상대 주소이고, 그 모듈이 customElements.define(tag, …) 을 한다.
  elements: [],
  // 로고·제품 이름 · 로그인 문구. null 이면 제품 기본.
  brand: null,
})

/** 칸 단위로 합친다 — 객체는 안으로 들어가고, 배열 · 값은 바꾼다. */
export function merge(base, over) {
  if (!over || typeof over !== 'object' || Array.isArray(over)) return over === undefined ? base : over
  const out = { ...base }
  for (const [k, v] of Object.entries(over)) {
    out[k] = base && typeof base[k] === 'object' && base[k] !== null && !Array.isArray(base[k])
      ? merge(base[k], v)
      : v
  }
  return out
}

/** 기본값 ← 빌드 때 확장 ← 실행 중 확장 순으로 합친 최종 값. */
export function resolveCustomer(...layers) {
  let out = DEFAULTS
  for (const layer of layers) out = merge(out, layer || {})
  if (out.features.constitution === null) {
    out = { ...out, features: { ...out.features, constitution: out.features.proposals } }
  }
  return out
}

export class ExtensionLoadError extends Error {}

/**
 * `/robo-runtime.json` 을 읽고, 고객이 있으면 그 확장 모듈을 불러온다.
 *
 * 결과:
 *  - `{ mode: 'build' }`   — JSON 이 없다(데스크톱 · 개발 서버 · 옛 web 이미지). 빌드 때 값만 쓴다.
 *  - `{ mode: 'none', customer }` — 서버가 고객 없음(default)이라고 했다.
 *  - `{ mode: 'runtime', customer, revision, url, ext }` — 확장을 불러왔다.
 * 고객이 있는데 모듈을 못 읽으면 `ExtensionLoadError`.
 */
export async function loadRuntimeExtension({
  fetchImpl = (u, o) => fetch(u, o),
  importImpl = (u) => import(/* @vite-ignore */ u),
  runtimeUrl = '/robo-runtime.json',
} = {}) {
  let res
  try {
    res = await fetchImpl(runtimeUrl, { cache: 'no-store' })
  } catch {
    return { mode: 'build' }
  }
  if (!res || !res.ok) return { mode: 'build' }
  let info
  try {
    info = await res.json()
  } catch {
    return { mode: 'build' }   // SPA fallback 으로 index.html 이 온 경우 등
  }
  if (!info || typeof info !== 'object') return { mode: 'build' }
  const customer = String(info.customer || '').trim().toLowerCase()
  if (!customer || customer === 'default') return { mode: 'none', customer: 'default' }
  if (!info.extension) {
    throw new ExtensionLoadError(`고객 ${customer} 의 화면 확장 주소가 없습니다(서버 확장 묶음 · ROBO_EXT_DIR 확인).`)
  }
  const url = withVersion(info.extension, info.revision)
  let mod
  try {
    mod = await importImpl(url)
  } catch (e) {
    throw new ExtensionLoadError(`고객 ${customer} 의 화면 확장을 읽지 못했습니다: ${url} (${e && e.message ? e.message : e})`)
  }
  const ext = mod && typeof mod === 'object' && 'default' in mod ? mod.default : mod
  if (!ext || typeof ext !== 'object') {
    throw new ExtensionLoadError(`고객 ${customer} 의 화면 확장이 값을 내지 않았습니다: ${url}`)
  }
  return { mode: 'runtime', customer, revision: info.revision || null, url, ext }
}

/** 이름에 해시가 없는 확장 파일 — 판이 바뀌면 주소를 바꿔 옛 캐시를 피한다. */
export function withVersion(url, revision) {
  if (!revision) return url
  return `${url}${url.includes('?') ? '&' : '?'}v=${encodeURIComponent(revision)}`
}

/** 확장의 `elements` 를 주소까지 푼다. 상대 module 은 확장 index.js 기준. 기준이 없으면(빌드 때 확장) 뺀다. */
export function resolveElements(elements, baseUrl, origin = (typeof location !== 'undefined' ? location.origin : 'http://localhost')) {
  if (!Array.isArray(elements)) return []
  const out = []
  for (const el of elements) {
    if (!el || typeof el.slot !== 'string' || typeof el.tag !== 'string' || !el.tag.includes('-')) continue
    if (typeof el.module !== 'string' || !el.module) continue
    const absolute = /^(https?:)?\/\//.test(el.module) || el.module.startsWith('/')
    if (!absolute && !baseUrl) continue
    const url = absolute ? el.module : new URL(el.module, new URL(baseUrl, origin)).pathname
    out.push({ slot: el.slot, tag: el.tag, url })
  }
  return out
}
