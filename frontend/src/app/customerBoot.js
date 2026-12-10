/**
 * 앱을 띄우기 전에 실행 중 고객 확장을 합친다 — `customerCore.loadRuntimeExtension` → `customer.applyRuntimeExtension`.
 *
 * 고객을 골랐는데 확장을 못 읽으면 앱을 띄우지 않고 이유를 보인다. 기본판으로 조용히 뜨면
 * 감춰야 할 탭 · 파일 이름 규칙이 빠진 화면이 나가므로(백엔드도 같은 경우 기동을 멈춘다).
 */
import { applyRuntimeExtension, sealCustomer, customerSource } from './customer.js'
import { loadRuntimeExtension } from './customerCore.js'

export async function bootCustomer() {
  const loaded = await loadRuntimeExtension()
  applyRuntimeExtension(loaded)
  sealCustomer()
  if (customerSource.mode === 'runtime') {
    console.info(`[robo] 고객 확장 ${customerSource.customer} (실행 중 · ${customerSource.revision || '판 미상'})`)
  }
}

export function showBootError(err) {
  console.error('[robo] 고객 확장을 읽지 못해 화면을 띄우지 않았습니다.', err)
  const el = document.getElementById('app') || document.body
  const box = document.createElement('div')
  box.setAttribute('role', 'alert')
  box.style.cssText = 'max-width:640px;margin:15vh auto;padding:24px;font:14px/1.6 system-ui,sans-serif;' +
    'border:1px solid #d33;border-radius:8px;background:#fff5f5;color:#611'
  const h = document.createElement('strong')
  h.textContent = '고객 확장을 읽지 못해 화면을 띄우지 않았습니다.'
  const p = document.createElement('p')
  p.textContent = (err && err.message) || String(err)
  const hint = document.createElement('p')
  hint.textContent = '서버 관리자: 확장 묶음 폴더(ROBO_EXT_DIR)와 ROBO_CUSTOMER 를 확인하세요.'
  box.append(h, p, hint)
  el.replaceChildren(box)
}
