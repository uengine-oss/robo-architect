# extensions/ — 고객 차이는 여기에만

robo-architect 는 **브랜치 하나(main)** 다. 고객·판은 브랜치가 아니라 빌드 입력이다.

```
extensions/
  _default/           고객 없음 = 지금 main 동작(빈 값)
    backend/__init__.py   register(app, registry) — 아무것도 안 넣는다
    frontend/index.js     export default { id: 'default' }
  example/            공개 견본 — 고객 확장이 채울 수 있는 자리를 가짜 값으로 보인다(코어 시험 · CI 행렬)
```

| 입력 | 어디서 | 효과 |
|---|---|---|
| `ROBO_CUSTOMER=<고객>` | API 기동 환경 | `api/extensions.py` 가 `extensions/<고객>/backend` 의 `register()` 를 불러 등록부를 채운다 |
| `VITE_CUSTOMER=<고객>` | web 빌드 | `@customer` → `extensions/<고객>/frontend/index.js` · 값은 `frontend/src/app/customer.js` 가 기본값과 합친다 |
| `VITE_EDITION=web\|desktop` | web 빌드 | `__ROBO_EDITION__` 상수 |

규칙
- 코어 코드에 고객 이름으로 분기(`if <고객>`)를 쓰지 않는다. 코어는 **등록부·`customer` 값만** 읽는다.
- 없는 고객을 고르면 빌드·기동이 멈춘다 — 기본 판으로 조용히 나가지 않게.
- 실제 고객 확장은 이 저장소에 두지 않는다 — 고객마다 private 저장소 `uengine-oss/robo-ext-<고객>` 에 `extensions/<고객>/` 을 두고, 그 저장소 CI 가 이 코어를 정한 커밋으로 받아 같은 자리에 복사한 뒤 `CUSTOMER=<고객>` 으로 굽는다(2026-12-09). 브랜치를 만들지 않는다.
- 새 고객 = `example/` 을 본보기로 private 저장소 하나.
- 기본 빌드에 고객 문자열이 새지 않는지 `node scripts/check-customer-leaks.mjs <dist>` 로, 코어 소스에 고객 이름이 남지 않았는지 `node scripts/check-customer-leaks.mjs --source` 로 본다(CI registry 단계).
- 고객 사내 SSO · 표준항목 공급원 같은 **고객 시스템에 붙는 코드**는 코어에 두지 않는다 — 확장이 `registry.auth_providers` · `registry.standard_item_providers` 에 꽂는다(견본: `example/backend`).
