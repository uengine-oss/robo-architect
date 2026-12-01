// 표준항목 배지 — 속성 표(PropertyEditorTable)와 데이터 탭 VO 필드 표(VoFieldsTable)가 같이 쓴다.
// 행 `row.std` 는 pickStd 로 고른 표준 칸들이다.

export const STD_KEYS = [
  'standardMatch', 'standardId', 'standardName', 'standardValueType', 'standardDataLength',
  'standardDecimalLength', 'standardCodeItem', 'standardCandidatesJson', 'standardScore', 'standardNote',
  'originalDisplayName', 'standardConfirmedBy', 'standardBatchId', 'originalName'
]

export function pickStd(p) {
  const out = {}
  for (const k of STD_KEYS) if (p?.[k] !== undefined && p?.[k] !== null) out[k] = p[k]
  return out
}

export function stdCandidateCount(row) {
  try { return (JSON.parse(row?.std?.standardCandidatesJson || '[]') || []).length } catch { return 0 }
}

export function stdBadgeLabel(row) {
  const s = row?.std || {}
  switch (s.standardMatch) {
    case 'matched': return `표준 ${s.standardId || ''}`
    case 'confirmed': return `✔ ${s.standardId || ''}${s.standardConfirmedBy === 'auto' ? ' 자동' : s.standardConfirmedBy === 'reference' ? ' 참조' : ''}`
    case 'suggested': return `추천 ${s.standardId || ''}`
    case 'candidates': return `후보 ${stdCandidateCount(row)}`
    case 'not_found': return '표준 없음'
    case 'unverified': return '표준 미확인'
    default: return '표준 찾기'
  }
}

export function stdBadgeTitle(row) {
  const s = row?.std || {}
  const head = s.standardName ? `${s.standardName} (${s.standardId})` : ''
  return [head, s.standardNote, '눌러서 표준을 검색 · 확정'].filter(Boolean).join(' · ')
}
