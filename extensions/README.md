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
| `llm_overrides` | 생성 모델 기본값 등 | **읽는 곳 없음** | 효과 없음 — 모델 기본값은 서버 `.env`(`LLM_MODEL`)로 정함 |
| `deliverable_policies` | 산출물 파일 이름 틀 · 형식 · ECM | **읽는 곳 없음**(백엔드) | 효과 없음 — 화면 쪽 `deliverables` 값(§2)이 실제로 쓰임 |
| `template_sets` | 코드 템플릿 묶음 | **읽는 곳 없음** | 효과 없음 — 템플릿은 이미지의 `templates/` 폴더에서 읽음(`api/features/code_templates/repository.py`) |

> "읽는 곳 없음" 세 자리는 자리만 있다. 코어가 읽기 시작할 때까지 확장이 값을 넣어도 동작이 바뀌지 않는다.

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

## 5. 실행 중 불러오기 (작업 중)

목표: 이미지에는 고객 코드를 넣지 않고(공통 이미지), **컨테이너를 띄울 때 환경 값이 가리키는 확장 묶음 폴더**에서
백엔드 · 화면 확장을 읽는다. 인터넷이 막힌 망에서도 되도록 확장 묶음은 이미지와 같은 길(Release 묶음 → 서버 폴더)로 옮긴다.
이 절은 구현이 끝나면 정확한 경로 · 환경 값으로 바꿔 적는다.
