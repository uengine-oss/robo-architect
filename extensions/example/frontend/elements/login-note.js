// 견본 고객 화면 조각 — 로그인 카드 아래 안내 한 줄(웹 컴포넌트 · 프레임워크 없음).
// 코어 `ExtSlot` 이 이 모듈을 import 하고 <example-login-note> 를 만들어 붙인다. `this.robo` 로 { customer, slot } 이 온다.
class ExampleLoginNote extends HTMLElement {
  connectedCallback() {
    const root = this.shadowRoot || this.attachShadow({ mode: 'open' })
    root.innerHTML = '<p style="margin:12px 0 0;font-size:12px;opacity:.75">견본 고객 안내 — 계정 문의는 사내 담당자에게.</p>'
  }
}
if (!customElements.get('example-login-note')) customElements.define('example-login-note', ExampleLoginNote)
