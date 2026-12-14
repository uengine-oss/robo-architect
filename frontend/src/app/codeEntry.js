/**
 * 코드 탭에 들어갈 때 "프로젝트 홈 생성"(PRD) 안내를 띄울지 — 레일 · 상단 바가 같은 규칙을 쓴다.
 *
 * 2026-12-01 사용자: 그 안내는 **문서 업로드로 설계를 끝낸 뒤** 코드 탭에 들어올 때 뜨는 것이다.
 * 프로포절을 진행 중이면 코드 탭은 그 제안의 샌드박스(worktree 셀)를 보여 줘야 한다 —
 * 셀이 아직 없으면(구현 시작 전) 코드 탭이 "Proposal 에서 구현 시작을 누르세요" 를 안내한다.
 *
 * 안내를 띄우는 때 = 프로젝트 홈(코드 폴더)이 없고 · 프로포절 셀도 없고 · 진행 중인 프로포절도 없을 때.
 */

const HOME_KEY = 'claude_code_workspace_root'
const SESSIONS_KEY = 'claude_code_workspace_sessions'
// 끝난 제안 — 이것들만 있으면 프로포절 흐름이 아니다
const DONE = new Set(['ACCEPTED', 'REJECTED', 'REVOKED', 'WITHDRAWN', 'CLOSED', 'ARCHIVED'])

function readLocal(key) {
  try { return localStorage.getItem(key) || '' } catch { return '' }
}

export function hasProjectHome() {
  return !!readLocal(HOME_KEY)
}

export function hasProposalSession() {
  try {
    const arr = JSON.parse(readLocal(SESSIONS_KEY) || '[]')
    return Array.isArray(arr) && arr.some((s) => s && s.kind === 'proposal')
  } catch {
    return false
  }
}

async function hasActiveProposal() {
  try {
    const r = await fetch('/api/proposals/')
    if (!r.ok) return false
    const list = await r.json()
    return Array.isArray(list) && list.some((p) => p && p.status && !DONE.has(String(p.status)))
  } catch {
    return false   // 프로포절을 못 쓰는 판(고객 판 등) — 문서 설계 흐름으로 본다
  }
}

/** true 면 코드 탭 대신 "프로젝트 홈 생성" 안내를 띄운다. */
export async function shouldAskProjectHome() {
  if (hasProjectHome() || hasProposalSession()) return false
  return !(await hasActiveProposal())
}
