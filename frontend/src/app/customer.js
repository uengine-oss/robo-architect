/**
 * 고객 확장이 화면에 주는 값 — **코어가 읽는 유일한 자리**.
 *
 * 값은 기본값(`customerCore.js` DEFAULTS) ← 빌드 때 확장(`@customer`) ← 실행 중 확장(`/ext/index.js`) 순으로 합친다.
 *  - 빌드 때: `VITE_CUSTOMER` 로 `@customer` 를 `extensions/<고객>/frontend/index.js` 에 잇는다(기본 `_default`).
 *  - 실행 중: web 컨테이너가 확장 묶음을 `/ext/` 로 내면 `customerBoot.js` 가 앱을 띄우기 전에 불러 합친다.
 * 코어 코드는 고객 이름으로 분기하지 않고 **이 값만** 본다 —
 * `if (customer === '<고객>')` 가 코어에 생기는 순간 고객 차이가 다시 브랜치처럼 퍼진다.
 *
 * ⚠ 이 모듈을 읽는 화면 모듈은 `customerBoot.js` 가 실행 중 확장을 합친 **뒤에** import 돼야 한다
 *   (`main.js` 가 boot 를 기다린 다음 `appMain.js` 를 import 한다). 그 뒤에는 값이 얼어 바뀌지 않는다.
 */
import ext from '@customer'
import { resolveCustomer, resolveElements } from './customerCore.js'

/** 이 화면의 고객 설정. boot 가 끝나면 얼린다(읽기 전용). */
export const customer = resolveCustomer(ext)

/** 값이 어디서 왔나 — 'build'(빌드 때) | 'runtime'(실행 중 확장) · 진단 · 슬롯용. */
export const customerSource = { mode: 'build', customer: customer.id, revision: null, url: null, elements: [] }

/** 실행 중 확장을 합친다 — boot 가 한 번 부른다. */
export function applyRuntimeExtension(loaded) {
  if (!loaded || loaded.mode !== 'runtime') {
    if (loaded && loaded.mode) customerSource.mode = loaded.mode === 'none' ? 'build' : loaded.mode
    return
  }
  const next = resolveCustomer(ext, loaded.ext)
  for (const k of Object.keys(customer)) delete customer[k]
  Object.assign(customer, next)
  Object.assign(customerSource, {
    mode: 'runtime', customer: loaded.customer, revision: loaded.revision, url: loaded.url,
    elements: resolveElements(next.elements, loaded.url),
  })
}

function deepFreeze(o) {
  if (o && typeof o === 'object' && !Object.isFrozen(o)) {
    Object.freeze(o)
    for (const v of Object.values(o)) deepFreeze(v)
  }
  return o
}

/** boot 끝 — 더는 바뀌지 않게 얼린다. */
export function sealCustomer() {
  deepFreeze(customer)
  Object.freeze(customerSource)
}

/** 판(edition) — `web` | `desktop`. 진단·로그용. 분기는 `customer` 값으로 한다. */
export const EDITION = typeof __ROBO_EDITION__ === 'string' ? __ROBO_EDITION__ : 'web'

/** 상단 탭 목록에서 이 고객이 감춘 것을 뺀다. */
export function visibleTabs(all) {
  const hidden = new Set(customer.shell.hiddenTabs || [])
  if (customer.features.templates === false) hidden.add('Template')
  return all.filter((t) => !hidden.has(t))
}
