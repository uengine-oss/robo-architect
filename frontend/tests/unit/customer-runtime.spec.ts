/**
 * 고객 확장 실행 중 불러오기(2026-12-09) — `/robo-runtime.json` → 확장 모듈 → 값 합치기.
 * 고객을 골랐는데 확장을 못 읽으면 기본판으로 조용히 뜨지 않고 멈춘다.
 */
import { test, expect } from '@playwright/test'
// @ts-expect-error 플레인 JS 모듈
import { loadRuntimeExtension, resolveCustomer, resolveElements, withVersion, ExtensionLoadError } from '../../src/app/customerCore.js'

const json = (body: unknown, ok = true) => async () => ({ ok, json: async () => body })

test('runtime.json 이 없으면 빌드 때 값만(데스크톱 · 개발 서버)', async () => {
  expect(await loadRuntimeExtension({ fetchImpl: async () => ({ ok: false }) })).toEqual({ mode: 'build' })
  expect(await loadRuntimeExtension({ fetchImpl: async () => { throw new Error('net') } })).toEqual({ mode: 'build' })
  // SPA fallback 으로 HTML 이 오면 json() 이 깨진다
  expect(await loadRuntimeExtension({ fetchImpl: async () => ({ ok: true, json: async () => { throw new SyntaxError('x') } }) })).toEqual({ mode: 'build' })
})

test('서버가 고객 없음이라 하면 아무것도 불러오지 않는다', async () => {
  let imported = false
  const r = await loadRuntimeExtension({ fetchImpl: json({ customer: 'default' }), importImpl: async () => { imported = true } })
  expect(r).toEqual({ mode: 'none', customer: 'default' })
  expect(imported).toBe(false)
})

test('고객이 있으면 확장을 판 번호를 붙여 불러온다', async () => {
  let asked = ''
  const r = await loadRuntimeExtension({
    fetchImpl: json({ customer: 'acme', extension: '/ext/index.js', revision: 'abc1234' }),
    importImpl: async (u: string) => { asked = u; return { default: { shell: { hiddenTabs: ['Code'] } } } },
  })
  expect(asked).toBe('/ext/index.js?v=abc1234')
  expect(r.mode).toBe('runtime')
  expect(r.customer).toBe('acme')
  expect(r.ext.shell.hiddenTabs).toEqual(['Code'])
})

test('고객이 있는데 확장을 못 읽으면 멈춘다(기본판으로 조용히 뜨지 않는다)', async () => {
  await expect(loadRuntimeExtension({
    fetchImpl: json({ customer: 'acme', extension: '/ext/index.js' }),
    importImpl: async () => { throw new TypeError('Failed to fetch dynamically imported module') },
  })).rejects.toBeInstanceOf(ExtensionLoadError)
  await expect(loadRuntimeExtension({ fetchImpl: json({ customer: 'acme' }) })).rejects.toBeInstanceOf(ExtensionLoadError)
})

test('합치기 순서: 기본값 ← 빌드 때 ← 실행 중', () => {
  const c = resolveCustomer({ ai: { gatewayName: '빌드' }, shell: { startTab: 'Legacy' } }, { ai: { gatewayName: '실행 중' } })
  expect(c.ai.gatewayName).toBe('실행 중')
  expect(c.shell.startTab).toBe('Legacy')
  expect(c.shell.hiddenTabs).toEqual([])
  expect(c.features.constitution).toBe(true)  // proposals 를 따라간다
  expect(resolveCustomer({ features: { proposals: false } }).features.constitution).toBe(false)
})

test('화면 조각 주소는 확장 index.js 기준 — 기준이 없으면(빌드 때 확장) 뺀다', () => {
  const els = [
    { slot: 'login.footer', tag: 'acme-note', module: './elements/note.js' },
    { slot: 'x', tag: 'nodash', module: './a.js' },          // 웹 컴포넌트 이름에는 - 가 있어야 한다
    { slot: 'y', tag: 'acme-abs', module: '/ext/elements/abs.js' },
  ]
  expect(resolveElements(els, '/ext/index.js?v=1', 'http://h')).toEqual([
    { slot: 'login.footer', tag: 'acme-note', url: '/ext/elements/note.js' },
    { slot: 'y', tag: 'acme-abs', url: '/ext/elements/abs.js' },
  ])
  expect(resolveElements(els, null, 'http://h')).toEqual([{ slot: 'y', tag: 'acme-abs', url: '/ext/elements/abs.js' }])
  expect(withVersion('/ext/index.js', null)).toBe('/ext/index.js')
})
