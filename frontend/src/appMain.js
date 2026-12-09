// 앱 본체 — `main.js` 가 고객 확장(실행 중)을 합친 **뒤에** import 한다(`app/customerBoot.js`).
import { createApp } from 'vue'
import { createPinia } from 'pinia'
import App from './App.vue'

import '@vue-flow/core/dist/style.css'
import '@vue-flow/core/dist/theme-default.css'
import './app/styles/main.css'
import './open-pencil-theme.css'

import { bootstrapAIDesign } from './features/aiDesign/bootstrap'
import { preloadKoreanFont } from './features/aiDesign/fonts'
// 백엔드 요청 헤더 인터셉터 — 어떤 데이터 fetch 보다 먼저 설치한다. 런처가 채워지면
// 모든 백엔드 요청이 신원(X-User-*)과 **Electron 이 고른 Neo4j 연결(X-Neo4j-*)** 을 함께 싣는다.
// 웹 모드에선 설치돼 있어도 no-op (세션·데스크톱 bridge 부재 → 백엔드 .env 폴백).
import { installBackendHeaderInterceptor } from './app/http.js'
import { useLanguageStore } from './app/language.store'
import { installLanguageFetchInterceptor } from './app/httpInterceptor'

const app = createApp(App)
app.use(createPinia())
installBackendHeaderInterceptor()

// Feature 031: install the global window.fetch patch that attaches
// Accept-Language to every outbound request. Must run AFTER Pinia is
// registered (the patch dereferences useLanguageStore() lazily on each
// call) and BEFORE any feature code issues a fetch. Touching the store
// once here forces its eager `initLanguage()` to run so the first fetch
// already has a value to read.
useLanguageStore()
installLanguageFetchInterceptor()

// Wire open-pencil's AI provider to the backend proxy. Pure static config —
// no backend fetch needed. The real provider/model/credentials live on the
// backend; the browser only needs SDK plumbing values to know where to POST.
bootstrapAIDesign()

// Preload a bundled Korean font for the CanvasKit renderer. open-pencil's
// default CJK fallback path (Google Fonts metadata API) is rate-limited, so
// without this Hangul renders as tofu in the FrameEditor.
preloadKoreanFont()

// Tabbed desktop shell (desktop/src/main/tabs.ts): a tab works on the project opened on the
// home, so it takes that session instead of showing the launcher. Must run before mount so the
// launcher gate never flashes.
async function adoptShellSession() {
  const shell = window.raShell
  if (!shell || !shell.session) return
  try {
    const s = await shell.session()
    if (!s) return
    const { useSessionStore } = await import('./features/desktop-launcher/stores/session-store.js')
    useSessionStore().commitProfile({
      identity: s.identity, activeConnectionId: s.connectionId, projectRoot: s.projectRoot, graph: s.graph,
    })
    try { localStorage.setItem('claude_code_workspace_root', s.projectRoot) } catch { /* ignore */ }
  } catch { /* no shell session — the launcher gate stays */ }
}

adoptShellSession().finally(() => app.mount('#app'))

