#!/usr/bin/env node
/**
 * 기본(default) 빌드에 **고객 문자열이 새지 않았나** 본다 — 단일 브랜치 통합 설계 §3-3 "새는 문자열 0".
 *
 *   node scripts/check-customer-leaks.mjs <폴더> [<폴더> …]            빌드 결과(번들)
 *   node scripts/check-customer-leaks.mjs --source [<폴더> …]          코어 소스(기본: SOURCE_ROOTS)
 *
 * 폴더 아래 텍스트 파일(map 제외)을 훑어 금지 문자열을 찾는다.
 * 하나라도 있으면 어느 파일에 무엇이 있는지 적고 1 로 끝난다.
 *
 * 왜 번들을 보나: 소스 grep 은 "import 경로에 없다" 를 증명하지 못한다. 고객 폴더를
 * 잘못 import 하면 소스에는 문자열이 없어도 번들에 들어간다.
 * 왜 소스도 보나(2026-12-09): 공개 코어에 고객 전용 코드 · 주소 · 이름이 남으면 번들에 안 들어가도
 * 저장소를 여는 순간 보인다. 고객 코드는 고객 private 확장에, 코어에는 흐름과 일반 이름만 둔다.
 * 소스 검사는 대소문자를 가리지 않는다. 문서 · 명세(docs · specs) · 배포 기록은 보지 않는다 — 지난 기록이다.
 */
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { basename, join, extname } from 'node:path'

// 고객별 금지 문자열. 고객을 더하면 여기에 한 줄.
const FORBIDDEN = {
  posco: ['poscodx', 'swpsso', 'searchDataDictionary', '설계_', 'P-GPT'],
}

// 코어 소스에 남으면 안 되는 고객 이름 · 시스템 이름(소문자로 비교).
const SOURCE_FORBIDDEN = {
  posco: ['posco', '포스코', 'swp', 'p-gpt', 'searchdatadictionary'],
}
const SOURCE_ROOTS = ['api', 'frontend/src', 'frontend/tests', 'docker', 'extensions', 'scripts', '.env.example']
// 이 검사 자체(금지 목록을 적어야 한다)
const SOURCE_SKIP = new Set(['check-customer-leaks.mjs'])
// 아직 남겨 둔 이름 — 지우기 전에 이유를 적는다.
//   template-poscodx  공개 MSAez 템플릿 저장소 이름(msa-ez/template-poscodx). 코어 이미지가 templates/ 로 굽고
//                     화면에 세트 이름으로 보인다 — 옮기면 세트 이름이 바뀌므로 따로 한다(2026-12-09).
const SOURCE_ALLOW = ['template-poscodx']

const TEXT = new Set(['.js', '.mjs', '.cjs', '.ts', '.vue', '.css', '.html', '.json', '.py', '.sh', '.ps1', '.md',
  '.yml', '.yaml', '.env', '.example', '.txt', '.conf', '.template', '.envsh'])

function* walk(dir) {
  if (statSync(dir).isFile()) { yield dir; return }
  for (const name of readdirSync(dir)) {
    if (name === 'node_modules' || name === '.git') continue
    const p = join(dir, name)
    const st = statSync(p)
    if (st.isDirectory()) yield* walk(p)
    else if (TEXT.has(extname(name)) && !name.endsWith('.map')) yield p
  }
}

const args = process.argv.slice(2)
const sourceMode = args[0] === '--source'
const roots = sourceMode ? (args.length > 1 ? args.slice(1) : SOURCE_ROOTS) : args
if (roots.length === 0) {
  console.error('사용법: node scripts/check-customer-leaks.mjs <폴더> [<폴더> …] | --source [<폴더> …]')
  process.exit(2)
}

const hits = []
let scanned = 0
for (const root of roots) {
  for (const file of walk(root)) {
    if (sourceMode && SOURCE_SKIP.has(basename(file))) continue
    scanned += 1
    const raw = readFileSync(file, 'utf8')
    let text = sourceMode ? raw.toLowerCase() : raw
    if (sourceMode) for (const a of SOURCE_ALLOW) text = text.split(a).join('')
    for (const [cust, words] of Object.entries(sourceMode ? SOURCE_FORBIDDEN : FORBIDDEN)) {
      for (const w of words) {
        const i = text.indexOf(w)
        if (i < 0) continue
        const line = text.slice(0, i).split(String.fromCharCode(10)).length
        hits.push(`${file}:${line}: ${cust} 문자열 "${w}"`)
      }
    }
  }
}

if (scanned === 0) {
  console.error(`훑은 파일이 0개다 — 빌드가 비었거나 경로가 틀렸다: ${roots.join(', ')}`)
  process.exit(2)
}
if (hits.length) {
  console.error(`고객 문자열이 ${sourceMode ? '코어 소스' : '기본 빌드'}에 샜다 (${hits.length}건):`)
  for (const h of hits) console.error('  ' + h)
  process.exit(1)
}
console.log(`OK — ${scanned}개 파일에 고객 문자열 0`)
