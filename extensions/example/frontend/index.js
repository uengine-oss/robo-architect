/**
 * 공개 견본 확장 — 화면 쪽. 고객 확장이 바꿀 수 있는 값을 **가짜 값으로** 보여 준다.
 * 값의 모양과 뜻은 `frontend/src/app/customer.js` 에 있다.
 * 실제 고객 확장은 private 저장소 `uengine-oss/robo-ext-<고객>` 에 둔다.
 */
export default {
  id: 'example',
  shell: {
    hiddenTabs: ['Proposals', 'Code'],
    startTab: 'Legacy',
  },
  features: {
    proposals: false,
    templates: true,
  },
  legacy: {
    sourceMode: 'upload',
  },
  projects: {
    requireRoot: false,
  },
  deliverables: {
    formats: ['docx'],
    fileNameTemplate: '산출물_{project}_{kind}_{yyyyMMdd}_{HHmmss}',
    ecm: false,
  },
  ai: {
    gatewayName: 'AI Gateway',
  },
  templates: {
    defaultSet: 'template-example',
    description: '이벤트 스토밍 요소로 Java 프로젝트를 생성합니다(견본).',
    packagePrefix: 'com.example',
  },
  // 고객 화면 조각(웹 컴포넌트) — 실행 중 불러온 확장에서만 끼운다(빌드 때 확장에서는 주소 기준이 없어 뺀다).
  // module 은 이 파일 기준 상대 주소. 그 모듈이 customElements.define(tag, …) 을 한다.
  elements: [
    { slot: 'login.footer', tag: 'example-login-note', module: './elements/login-note.js' },
  ],
}
