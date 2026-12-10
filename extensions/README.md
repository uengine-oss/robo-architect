# extensions/ — 고객 차이를 코어에 붙이는 자리

robo-architect 는 **브랜치 하나**로 간다. 고객 · 판 차이는 브랜치가 아니라 **확장(이 폴더 자리에 들어오는 코드)**
과 **환경 값**으로만 낸다. 이 문서는 "코어의 어느 파일이 확장의 무엇을, 언제, 어떻게 읽는가"를 정확히 적는다.

- 이 저장소(public)에는 `_default`(빈 확장)와 `example`(공개 견본)만 있다.
- 실제 고객 확장은 고객마다 private 저장소 `uengine-oss/robo-ext-<고객>` 의 `extensions/<고객>/` 에 있다.
- 2026-12-09 기준 확장은 **이미지를 구울 때** 이 자리로 복사돼 들어간다. 실행 중 불러오기(띄울 때 환경 값으로
  확장 묶음을 읽기)는 §5 — 작업 중.

```text
extensions/
  __init__.py              파이썬 패키지 표시(extensions.<고객>.backend 로 import 된다)
  _default/                고객 없음 = 기본 동작
    backend/__init__.py      register(app, registry): 아무것도 넣지 않는다
    frontend/index.js        export default { id: 'default' }
  example/                 공개 견본 — 모든 자리를 가짜 값으로 채운다(코어 시험 · CI 행렬이 쓴다)
    backend/__init__.py      ExampleSso · ExampleStandardItems · 산출물 · 템플릿 · env 기본값
    frontend/index.js        화면 값 견본
  <고객>/                  (이 저장소에는 없다 — 굽기 때 고객 저장소에서 온다)
```

---

## 1. 백엔드 — `api/extensions.py`

### 1-1. 언제 읽나

| 프로세스 | 부르는 곳 | 시점 |
|---|---|---|
| architect-api | `api/main.py:616` `load_extensions(app)` | 모듈 끝 — 코어 라우터를 다 붙인 뒤, 기동 전에 한 번 |
| authority(중앙 권한 서버) | `api/authority.py:132` `load_extensions(app)` | 같음 |

### 1-2. 어떻게 고르고 읽나 (`load_extensions`)

1. 고객 이름 = 환경변수 `ROBO_CUSTOMER`(소문자, 비면 `default`). 모양은 `^[a-z][a-z0-9_]{0,31}$`.
2. 폴더 = `extensions/<고객>/backend/__init__.py`(`default` 는 `_default`). import 경로 `extensions.<고객>.backend`.
3. **고객을 골랐는데 폴더가 없으면 기동을 멈춘다**(`ExtensionError`) — 고객 기능(SSO 등)이 조용히 빠진 판이 뜨지 않게.
4. import 가 깨져도 멈춘다.
5. 설치된 파이썬 패키지의 entry point `robo.extensions`(이름 = 고객)도 같이 부른다 — 폴더 대신 pip 패키지로 붙이는 길.
6. 각 `register(app, registry)` 를 부른 뒤
   - `env_defaults` 를 **비었거나 없는 환경변수에만** 채운다(서버 `.env` 값이 늘 이긴다),
   - `routers` 를 `app.include_router` 로 붙인다.
7. 한 프로세스는 한 고객만 읽는다(다른 이름으로 다시 부르면 멈춤).

### 1-3. 등록부 자리 — 누가 실제로 읽나

| 자리 | 확장이 넣는 것 | 코어에서 읽는 곳 | 효과 |
|---|---|---|---|
| `auth_providers[이름]` | SSO 공급자를 만드는 함수(`SsoProvider` 모양) | `api/features/auth/sso.py` `get_sso_provider` → `auth/config.py` · `auth/router.py`(`/api/auth/provider` · `/sso/init` · `/sso/valid`) · `api/authority.py:28` | `.env` `AUTH_PROVIDER=<이름>` 이 고름. 등록 안 된 이름이면 기동 · 요청에서 거절 |
| `standard_item_providers[이름]` | 표준항목 공급원을 만드는 함수(`url` 하나를 받음) | `api/features/standard_items/annotate.py` `get_standard_provider` | `ROBO_STANDARD_MCP_URL` 이 있고 공급원이 꽂혀 있으면 켬. 여럿이면 `ROBO_STANDARD_PROVIDER` 로 고름 |
| `env_defaults` | 환경변수 기본값 | `load_extensions` 가 바로 적용 | 고객 주소 · 기능 끔(`ROBO_FIGMA_ENABLED=false` 등) |
| `routers` | FastAPI 라우터 | `load_extensions` 가 바로 붙임 | 고객 전용 API |
| `llm_overrides["default_model"]` | 생성 모델 기본값 | `api/platform/llm_model_choice.py` `default_model` | `.env` `LLM_MODEL` 이 비었을 때만(12-10). 다른 키는 읽지 않음 |
| `deliverable_policies` | (옛 자리) | **읽지 않음 · 지우지 않음** | 산출물 정책은 화면 쪽 `deliverables` 값(§2)이 정함. 옛 묶음이 여기에 쓰므로 자리만 남김(12-10) |
| `template_sets` | 코드 템플릿 묶음 | **읽는 곳 없음** | 효과 없음 — 템플릿은 이미지의 `templates/` 폴더에서 읽음(`api/features/code_templates/repository.py`) |

> `template_sets` 는 코어가 읽게 바꾼 뒤 템플릿을 확장 묶음으로 옮긴다(다음 단계). `deliverable_policies` 는 새 확장에서 쓰지 않는다.

### 1-4. 공급자 계약

- SSO: `api/features/auth/sso.py` — `name` · `label` · `missing_settings()` · `build_redirect_url(callback)` ·
  `async validate(token) -> (사용자 dict | None, 사유)` · `describe()`. 사용자 dict 칸은 그 파일 머리말.
- 표준항목: `api/features/standard_items/contracts.py` — `source` · `async search(keyword) -> StandardLookup`(예외를 내지 않는다).
- 확장은 **코어 이미지에 이미 깔린 파이썬 꾸러미만** 쓸 수 있다(확장이 꾸러미를 더 깔지 않는다).

---

## 2. 화면 — `frontend/src/app/customer.js`

### 2-1. 어떻게 들어오나

1. 빌드 환경변수 `VITE_CUSTOMER`(비면 `default`) → `frontend/vite.config.js:41-46` 가
   `extensions/<고객>/frontend/index.js` 를 별칭 **`@customer`** 로 잇는다. 파일이 없으면 빌드가 멈춘다.
2. `frontend/src/app/customer.js` 가 `import ext from '@customer'` 하고 기본값(`DEFAULTS`)과 칸 단위로 합쳐
   `customer`(읽기 전용)를 낸다. **코어 화면은 이 `customer` 값만 본다** — 고객 이름으로 분기하지 않는다.
3. 값은 번들 안에 들어간다(빌드 때 정해짐).

### 2-2. 칸과 읽는 곳

| 칸 | 읽는 곳 | 효과 |
|---|---|---|
| `shell.hiddenTabs` · `features.templates` | `customer.js` `visibleTabs` → `SideRail.vue` · `TopBar.vue` | 상단 탭 감춤 |
| `shell.startTab` | `App.vue:92` | 처음 열 탭 |
| `features.proposals` · `constitution` | `featureVisibility.js:27,45` | Proposals · 헌장 진입점 |
| `legacy.sourceMode` | `AnalysisPanel.vue:93` | 레거시 분석 원본: 경로 / 폴더 올리기 |
| `legacy.hiddenFeatures` | `SideRail.vue:17` · `AnalysisPanel.vue:157`(분석기에도 넘김) | 레거시 메뉴 · 분석기 안 버튼 감춤 |
| `projects.requireRoot` | `LauncherView.vue:66,80` | 새 프로젝트에 작업 폴더를 받나 |
| `deliverables.formats` · `ecm` · `fileNameTemplate` | `ExportDocumentDialog.vue:19,22,333` · `exportDocument/fileName.js` | 내보내기 형식 · 문구 · 파일 이름 |
| `ai.gatewayName` | `AiRoutingSection.vue:23` · `LlmModelSection.vue:14` | 화면에 쓰는 게이트웨이 이름 |
| `templates.defaultSet` · `description` · `packagePrefix` | `TemplatePanel.vue:25-27` | 템플릿 탭 기본값 |

### 2-3. 분석기 화면 — 이미 실행 중에 불러온다(Module Federation)

레거시 분석 탭의 화면은 다른 저장소(`robo-analyzer/robo-data-frontend`, 서브모듈)다. 코어와 **따로 빌드**되고,
코어는 실행 중에 그 `remoteEntry.js` 를 불러 `mount(el)` 한다(`AnalysisPanel.vue:125`, `vite.config.js` `federation`).
- 웹 판: `Dockerfile.web` 이 분석기를 따로 빌드해 `/analyzer/` 에 두고, 코어는 `/analyzer/assets/remoteEntry.js?v=<빌드>` 를 부른다.
- 데스크톱: 같은 폴더를 `app://app/analyzer/` 로 낸다.
- 고객 값 `legacy.hiddenFeatures` 는 mount 인자로 분석기에 넘어간다.

---

## 3. 이미지 — 어디서 고객 폴더가 들어가나

| 이미지 | 파일 | 하는 일 |
|---|---|---|
| architect-api | `docker/Dockerfile.api` 의 `ext` 단계(21-26) · 77-79 | `extensions/` 에서 `_default` 와 `<CUSTOMER>` 만 남겨 복사, `ENV ROBO_CUSTOMER=<CUSTOMER>` |
| authority | `docker/Dockerfile.authority` 23-28 · 106-108 | 같음 |
| web | `docker/Dockerfile.web` 31-36 · 62-71 | 같은 폴더를 두고 `VITE_CUSTOMER=<CUSTOMER>` 로 화면을 빌드 |

고객 저장소의 CI 가 코어를 정한 커밋으로 받고, 자기 `extensions/<고객>` 을 이 자리에 복사한 뒤 `CUSTOMER=<고객>` 으로 굽는다.

---

## 4. 지키는 것

- 코어 코드에 고객 이름으로 분기(`if <고객>`)를 쓰지 않는다. 코어는 등록부 · `customer` 값만 읽는다.
- 고객 시스템에 붙는 코드(사내 SSO · 사내 표준 사전 등)는 코어에 두지 않는다 — 확장이 자리에 꽂는다.
- 없는 고객을 고르면 빌드 · 기동이 멈춘다.
- 누출 검사: 빌드 결과 `node scripts/check-customer-leaks.mjs <dist>` · 코어 소스 `node scripts/check-customer-leaks.mjs --source`
  (CI `customer-matrix.yml` 의 registry · web 단계).
- 새 고객 = `example/` 을 본보기로 private 저장소 하나. 브랜치를 만들지 않는다.

---

## 5. 실행 중 불러오기 — 환경 값 + 서버 폴더(2026-12-09)

이미지에는 고객 코드를 넣지 않고(공통 이미지 · `CUSTOMER=default` 로 굽는다), **컨테이너가 뜰 때** 환경 값이
가리키는 확장 묶음 폴더에서 백엔드 · 화면 확장을 읽는다. 인터넷이 필요 없다 — 묶음은 이미지와 같은 길
(Release 자산 → curl 또는 파일로 옮김 → 서버 폴더)로 간다. 빌드 때 넣는 길(§2-1 · §3)은 데스크톱 판 · 개발용으로 남는다.

### 5-1. 환경 값

| 값 | 받는 컨테이너 | 뜻 |
|---|---|---|
| `ROBO_CUSTOMER` | web · architect-api · authority | 고를 고객. 비우거나 `default` 면 확장 없음 |
| `ROBO_EXT_DIR` | 같음 | 컨테이너 안 묶음 폴더(compose 는 `/opt/robo-ext` · 서버 폴더를 읽기 전용으로 붙인다) |

고객을 골랐는데 `<ROBO_EXT_DIR>/<고객>` 이 없으면 **세 컨테이너 모두 뜨지 않는다** — 기본판으로 조용히 뜨면
SSO · 파일 이름 규칙 · 표준항목이 빠진 화면이 나가므로.

### 5-2. 묶음 모양

```
<ROBO_EXT_DIR>/
  manifest.json             {customer, revision, built_at, core_compat}
  <고객>/__init__.py
  <고객>/backend/__init__.py  register(app, registry) — §1-4 계약 그대로
  <고객>/backend/*.py
  <고객>/frontend/index.js    export default { …§2-2 칸… , elements: [...] }
  <고객>/frontend/…           index.js 가 상대 주소로 부르는 파일(웹 컴포넌트 등)
```

백엔드 확장은 **코어 이미지에 이미 있는 파이썬 꾸러미만** 쓸 수 있다(묶음에 꾸러미를 넣지 않는다).
화면 확장은 빌드를 거치지 않는 **순수 ES 모듈**이다(bare import 금지 — 같은 묶음 안 상대 주소만).

### 5-3. 백엔드 — `api/extensions.py`

1. `_module_for` 가 `ROBO_EXT_DIR` 이 있으면 `<dir>/<고객>/backend/__init__.py` 를 찾는다.
2. 있으면 `extensions` 패키지의 `__path__` **앞에** 그 폴더를 넣는다(`_mount_external`) — import 이름은
   `extensions.<고객>.backend` 그대로라 확장 안의 상대 import · 등록부 계약이 바뀌지 않는다.
   이미지 안에 같은 고객이 있어도 묶음 쪽이 이긴다(`_forget_other_copies`).
3. 가리켰는데 없으면 이미지 안 것으로 바꾸지 않고 `ExtensionError` 로 멈춘다.
4. 읽은 결과는 `extension_info()` — 로그 `[extensions] customer=… source=dir revision=…` ·
   architect-api `/api/health` · authority `/healthz` 의 `extension` 칸. 현장에서 어느 확장 판이 붙었는지 여기서 본다.

시험: `api/tests/test_extensions.py` 의 `ROBO_EXT_DIR` 다섯 건.

### 5-4. 화면 — 앱보다 먼저

```
web 컨테이너 시작
  docker/nginx/16-robo-ext.envsh      ROBO_CUSTOMER · ROBO_EXT_DIR 확인
     ├ 고객 없음  → /robo-runtime.json = {"customer":"default"}
     ├ 고객 있음  → /usr/share/nginx/html/ext → <ROBO_EXT_DIR>/<고객>/frontend (심볼릭 링크)
     │              /robo-runtime.json = {"customer","extension":"/ext/index.js","revision"}
     └ 폴더 없음  → 컨테이너가 멈춘다
  default.conf.template               /robo-runtime.json(no-store) · /ext/(no-cache · 링크 따라감)

브라우저
  src/main.js            bootCustomer() 를 기다린 **뒤에** import('./appMain.js')
  app/customerBoot.js    loadRuntimeExtension() → applyRuntimeExtension() → sealCustomer()
  app/customerCore.js    /robo-runtime.json 읽기 · import('/ext/index.js?v=<revision>') · 합치기(기본값 ← 빌드 때 ← 실행 중)
  app/customer.js        합친 값을 `customer` 에 채우고 얼린다 — 코어 화면은 여전히 이것만 읽는다
```

- 앱 모듈을 **동적으로** 불러오는 까닭: `featureVisibility.js` · `TemplatePanel.vue` 처럼 import 되는 순간
  `customer` 를 읽는 모듈이 있다. 확장을 합치기 전에 그것들이 읽히면 기본값으로 굳는다.
- `/robo-runtime.json` 이 없으면(데스크톱 · `vite dev` · 옛 web 이미지) 빌드 때 값만 쓴다.
- 고객이 있는데 `/ext/index.js` 를 못 읽으면 앱을 띄우지 않고 이유를 보인다(`showBootError`).

### 5-5. 화면 조각(웹 컴포넌트) — `app/ExtSlot.vue`

확장의 `elements: [{ slot, tag, module }]` 가운데 그 자리 이름의 것을 끼운다. `module` 은 확장 `index.js` 기준
상대 주소이고, 그 모듈이 `customElements.define(tag, …)` 한다. 조각에는 `node.robo = { customer, slot }` 이 들어간다.
못 읽으면 그 자리만 비우고 경고를 남긴다(앱은 계속).

| 자리 | 파일 |
|---|---|
| `login.footer` | `features/auth/ui/LoginView.vue` 로그인 카드 아래 |
| `settings.section` | `app/layout/SettingsPanel.vue` 모델 절 아래 |

견본: `extensions/example/frontend/elements/login-note.js`. 자리를 늘릴 때는 코어에 `<ExtSlot name="…">` 만 더한다.

### 5-6. 서버에 묶음을 놓는 길(고객 배포 저장소 — private)

고객 배포 저장소의 `make-ext-bundle.sh` 가 커밋된 `extensions/<고객>` 으로 `robo-ext.tar.gz`(+ `.sha256`)를 만들어
Release 에 이미지 묶음과 같이 올린다. 서버의 `update.sh` 가 받아 대조하고 `./ext` 로 바꿔 넣는다(옛 것 `ext.prev`).
인터넷이 막힌 서버는 `fetch-release.sh` 로 받은 파일을 옮겨 `OFFLINE=1 bash update.sh …`.
분할 배치에서는 **두 서버 모두**에 둔다 — AP(web · architect-api) · DB(authority).

### 5-7. 방식 정리 — 백엔드 훅 · 마이크로 프론트엔드

| 층 | 방식 | 확장을 바꾸면 |
|---|---|---|
| 백엔드 | **훅(플러그인)** — 확장의 `register(app, registry)` 를 기동 때 불러 등록부 자리(SSO · 표준항목 · 환경 기본값 · 전용 API)에 고객 구현을 꽂음 | 기동 때 **한 번** 읽음 → architect-api · authority 를 다시 띄움(이미지는 그대로) |
| 화면 — 조각 | **마이크로 프론트엔드(웹 컴포넌트)** — 별도 저장소의 화면 부품을 브라우저가 실행 중에 `import` 해 코어의 `ExtSlot` 자리에 끼움 · 프레임워크 무관 · 코어와 따로 배포 | 서버 폴더 파일만 바꾸면 **새로고침**으로 붙음(web 다시 띄우지 않음) |
| 화면 — 분석기 | **마이크로 프론트엔드(Module Federation)** — 다른 저장소에서 따로 빌드한 앱을 불러와 `mount` | 그 앱의 빌드 판을 바꿈 |
| 화면 — 값 | **설정 주입** — 감출 탭 · 파일 이름 틀 같은 값을 같은 길로 실행 중에 불러와 합침(부품이 아니라 값) | 새로고침 |

아직 약한 점(쓰임이 늘면 보강):
- 조각을 끼울 자리가 두 곳(`login.footer` · `settings.section`)뿐임 — 고객 화면이 더 필요하면 코어에 `<ExtSlot>` 자리를 늘림.
- 조각은 빌드를 거치지 않는 순수 ES 모듈 전제임 — 고객이 Vue · React 로 크게 만들면 확장 저장소에 조각 빌드 단계를 둠.
- 조각과 코어 사이 계약이 단순함 — 넘기는 값은 `node.robo = { customer, slot }` 하나, 판 맞추기는 `manifest.json` 의 `core_compat` 정도.

### 5-8. 남은 것

- 템플릿 묶음(`templates/`)은 아직 이미지 안에 있다 — `template_sets` 자리를 코어가 읽게 한 뒤 묶음으로 옮긴다.
- `deliverable_policies` 는 옛 자리(읽지 않음 · 호환으로만 남김) · `llm_overrides` 는 `default_model` 만 읽는다(§1-3).
