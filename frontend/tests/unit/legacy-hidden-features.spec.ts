/**
 * 레거시 메뉴 감추기 — 고객 확장의 `legacy.hiddenFeatures`.
 *
 * 예: 어떤 고객의 AGE 판에서는 데이터 소스 연결(fabric)이 동작하지 않아 `datasources` 를 감춘다(2026-12-09).
 * 레일은 이 함수로 거르고, 같은 값을 분석기 mount 에 넘겨 그 기능에 기대는 버튼까지 숨긴다.
 */
import { test, expect } from '@playwright/test'
// @ts-expect-error 플레인 JS 모듈
import { LEGACY_FEATURES, filterLegacyFeatures } from '../../src/features/analysis/legacyNav.js'

const ids = (list: Array<{ id: string }>) => list.map((f) => f.id)

test('감출 것이 없으면 네 메뉴 그대로', () => {
  expect(ids(filterLegacyFeatures(LEGACY_FEATURES, []))).toEqual(['upload', 'datasources', 'graph', 'schema'])
  expect(ids(filterLegacyFeatures(LEGACY_FEATURES, undefined))).toEqual(['upload', 'datasources', 'graph', 'schema'])
})

test('datasources 를 감추면 레일에서 빠지고 순서는 그대로', () => {
  expect(ids(filterLegacyFeatures(LEGACY_FEATURES, ['datasources']))).toEqual(['upload', 'graph', 'schema'])
})

test('모르는 id 는 무시한다', () => {
  expect(ids(filterLegacyFeatures(LEGACY_FEATURES, ['nope']))).toHaveLength(4)
})
