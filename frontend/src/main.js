// 시작점 — 고객 확장을 먼저 합치고(실행 중 불러오기), 그다음 앱을 띄운다.
//
// 화면 모듈 여럿이 import 되는 순간 `customer` 값을 읽는다(예: featureVisibility.js). 그래서 앱 모듈은
// 확장을 합친 **뒤에** 동적으로 import 한다. 실행 중 확장이 없으면(데스크톱 · 개발) 바로 넘어간다.
import { bootCustomer, showBootError } from './app/customerBoot.js'

bootCustomer()
  .then(() => import('./appMain.js'))
  .catch(showBootError)
