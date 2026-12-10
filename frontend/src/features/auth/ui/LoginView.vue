<script setup>
/**
 * 로그인 화면.
 *
 * 세 가지를 한 화면에서 다룬다 — 로그인, 승인 대기 안내, 거절 안내. 상태마다
 * 화면을 따로 두면 "왜 못 들어가는지"를 사용자가 스스로 알아내야 한다.
 *
 * 개발용 로그인 칸은 **서버가 켜져 있다고 답할 때만** 뜬다. 화면에 숨겨 두고
 * 서버에서 막는 방식이 아니라, 서버의 대답을 그대로 보여 준다.
 */
import { ref, computed, onMounted } from 'vue'
import { useAuthStore } from '../auth.store.js'
import ExtSlot from '@/app/ExtSlot.vue'

const auth = useAuthStore()
const loginId = ref('')
const password = ref('')
const error = ref('')
const busy = ref(false)

const devLogin = computed(() => (auth.provider || {}).devLogin || {})
const devAccounts = computed(() => devLogin.value.accounts || [])

/** 계정을 고르면 아이디만 채운다. 비밀번호는 서버가 알려 주지 않는다. */
function pick(account) {
  loginId.value = account.loginId
  password.value = ''
}
/** 서버가 알려 준 SSO 공급자(고객 확장이 꽂는다) — 없으면 SSO 버튼이 없다 */
const sso = computed(() => (auth.provider || {}).sso || null)
const ssoAvailable = computed(() => !!sso.value)
/** 버튼 · 안내 문구의 이름 — 공급자가 준 label(예: 사내 SSO 이름) */
const ssoLabel = computed(() => (sso.value && sso.value.label) || 'SSO')

/** SSO 세션을 확인하러 다녀오는 중 — 버튼 대신 안내만 보인다 */
const autoSso = ref(false)

const SSO_RETURN_TEXT = {
  missing: '로그인 결과를 받지 못했습니다.',
  invalid: '로그인 확인에 실패했습니다.',
}

onMounted(async () => {
  const reason = auth.takeSsoReturnReason()
  await auth.loadProvider()
  if (devLogin.value.loginId) loginId.value = devLogin.value.loginId
  // SSO 세션이 있으면 버튼을 누르지 않아도 들어간다(새 탭 · 콜백이 토큰 없이 돌아온 경우 포함)
  if (auth.shouldAutoSso()) {
    autoSso.value = true
    try {
      if (await auth.autoSsoLogin()) return
    } catch (e) {
      error.value = e.message || 'SSO 를 시작하지 못했습니다.'
    }
    autoSso.value = false
  }
  if (reason && !error.value) {
    error.value = `${ssoLabel.value} ` + (SSO_RETURN_TEXT[reason] || '로그인을 마치지 못했습니다.') + ' 다시 시도해 주세요.'
  }
})

async function submitDev() {
  error.value = ''
  busy.value = true
  try {
    const body = await auth.devLogin(loginId.value, password.value)
    if (!body.accessToken) error.value = ''   // 상태 안내로 넘어간다
  } catch (e) {
    error.value = e.message || '로그인하지 못했습니다.'
  } finally {
    busy.value = false
  }
}

async function submitSso() {
  error.value = ''
  busy.value = true
  try {
    await auth.ssoLogin()
  } catch (e) {
    error.value = e.message || 'SSO 를 시작하지 못했습니다.'
    busy.value = false
  }
}
</script>

<template>
  <div class="login">
    <div class="login__card">
      <!-- Ra(lite) 브랜드로 통일 — 레일·설치본 아이콘과 같은 상자 -->
      <img class="login__mark" src="/brand/ra-box.svg" alt="" />
      <div class="login__brand">Robo Architect</div>
      <div class="login__line"></div>

      <!-- 승인 대기 -->
      <template v-if="auth.pending">
        <h1 class="login__title">승인을 기다리는 중입니다</h1>
        <p class="login__desc">
          계정은 만들어졌습니다. 관리자가 승인하면 바로 사용할 수 있습니다.<br />
          승인 뒤 다시 로그인해 주세요.
        </p>
        <div class="login__who" v-if="auth.user">
          {{ auth.user.displayName || auth.user.uid }}
          <span v-if="auth.user.department"> · {{ auth.user.department }}</span>
        </div>
        <button class="login__ghost" @click="auth.logout()">다른 계정으로</button>
      </template>

      <!-- 거절 -->
      <template v-else-if="auth.rejected">
        <h1 class="login__title">접근이 거절된 계정입니다</h1>
        <p class="login__desc">관리자에게 문의해 주세요.</p>
        <button class="login__ghost" @click="auth.logout()">다른 계정으로</button>
      </template>

      <!-- 로그인 -->
      <template v-else>
        <h1 class="login__title">로그인이 필요합니다</h1>
        <p class="login__desc">사내 인증으로 들어갑니다.</p>

        <p v-if="autoSso" class="login__note">{{ ssoLabel }} 로그인을 확인하고 있습니다…</p>
        <button v-else-if="ssoAvailable" class="login__primary" :disabled="busy" @click="submitSso">
          {{ ssoLabel }} 로 로그인
        </button>
        <p v-else class="login__note">
          SSO 가 설정돼 있지 않습니다 (<code>AUTH_PROVIDER</code>).
        </p>

        <!-- 개발용 우회. 서버가 켜져 있다고 답할 때만 보인다. -->
        <form v-if="devLogin.enabled" class="login__dev" @submit.prevent="submitDev">
          <div class="login__devhead">
            개발용 로그인
            <span class="login__devwarn">사내 배포본에서는 꺼져 있어야 합니다</span>
          </div>
          <!-- 계정이 여럿이면 골라 넣는다. 아이디를 외우게 하면 시크릿 창에서
               다른 사람으로 들어가 보는 일 자체를 안 하게 된다. -->
          <div v-if="devAccounts.length > 1" class="login__accounts">
            <button v-for="a in devAccounts" :key="a.loginId" type="button"
                    class="login__account" :class="{ 'login__account--on': loginId === a.loginId }"
                    @click="pick(a)">
              {{ a.name || a.loginId }}
              <span class="login__accountid">{{ a.loginId }}</span>
            </button>
          </div>
          <input v-model="loginId" class="login__input" placeholder="아이디" autocomplete="username" />
          <input v-model="password" type="password" class="login__input" placeholder="비밀번호"
                 autocomplete="current-password" />
          <button class="login__secondary" type="submit" :disabled="busy">들어가기</button>
        </form>

        <p v-if="error" class="login__error">{{ error }}</p>
      </template>
      <!-- 고객 화면 조각(실행 중 확장 · 없으면 아무것도 안 그림) -->
      <ExtSlot name="login.footer" />
    </div>
  </div>
</template>

<style scoped>
/* 앱의 디자인 토큰을 쓴다 — 색을 직접 박으면 테마를 바꿨을 때 이 화면만 남는다. */
.login { position:fixed; inset:0; display:flex; align-items:center; justify-content:center;
  background:var(--color-bg); font-family:var(--font-main); z-index:9999; }
.login__card { width:380px; background:var(--color-bg-secondary);
  border:1px solid var(--color-border); border-radius:var(--radius-md);
  padding:var(--spacing-xl) 36px; text-align:center; }
.login__mark { display:block; width:44px; height:44px; margin:0 auto 10px; filter: var(--brand-filter, invert(1)); }
.login__brand { font-size:0.7rem; font-weight:700; letter-spacing:3px; text-transform:uppercase;
  color:var(--color-accent); }
.login__line { width:44px; height:2px; background:var(--color-accent);
  margin:var(--spacing-md) auto var(--spacing-lg); }
.login__title { font-size:1.15rem; font-weight:600; color:var(--color-text-bright);
  margin:0 0 var(--spacing-sm); }
.login__desc { font-size:0.8rem; color:var(--color-text-light); line-height:1.7;
  margin:0 0 var(--spacing-lg); }
.login__who { font-size:0.78rem; color:var(--color-text); background:var(--color-bg-tertiary);
  border-radius:var(--radius-sm); padding:var(--spacing-sm) 12px; margin-bottom:var(--spacing-md); }
.login__primary { width:100%; padding:10px; border:none; border-radius:var(--radius-sm);
  background:var(--color-accent); color:#fff; font-size:0.82rem; font-weight:600;
  font-family:inherit; cursor:pointer; transition:opacity .2s ease; }
.login__primary:hover:not(:disabled) { opacity:.88; }
.login__primary:disabled { opacity:.5; cursor:default; }
.login__secondary { width:100%; padding:8px; border:1px solid var(--color-border);
  border-radius:var(--radius-sm); background:var(--color-bg-tertiary); color:var(--color-text);
  font-size:0.8rem; font-family:inherit; cursor:pointer; transition:all .2s ease; }
.login__secondary:hover:not(:disabled) { border-color:var(--color-accent);
  color:var(--color-text-bright); }
.login__ghost { border:none; background:none; color:var(--color-text-light); font-size:0.74rem;
  font-family:inherit; cursor:pointer; text-decoration:underline; }
.login__ghost:hover { color:var(--color-text); }
.login__note { font-size:0.74rem; color:var(--color-text-light); }
.login__note code { background:var(--color-bg-tertiary); padding:1px 5px;
  border-radius:var(--radius-sm); font-family:var(--font-mono); }
.login__dev { margin-top:var(--spacing-lg); padding-top:var(--spacing-md);
  border-top:1px dashed var(--color-border); text-align:left; }
.login__devhead { font-size:0.72rem; font-weight:600; color:var(--color-text);
  margin-bottom:var(--spacing-sm); }
.login__devwarn { display:block; font-weight:400; color:var(--color-warning); margin-top:3px; }
.login__accounts { display:flex; gap:6px; margin-bottom:var(--spacing-sm); flex-wrap:wrap; }
.login__account { flex:1 1 auto; padding:6px 8px; border:1px solid var(--color-border);
  border-radius:var(--radius-sm); background:var(--color-bg); color:var(--color-text);
  font-size:0.72rem; font-family:inherit; cursor:pointer; text-align:left;
  transition:all .15s ease; }
.login__account:hover { border-color:var(--color-accent); }
.login__account--on { border-color:var(--color-accent); color:var(--color-text-bright); }
.login__accountid { display:block; font-size:0.66rem; color:var(--color-text-light);
  font-family:var(--font-mono); margin-top:2px; }
.login__input { width:100%; padding:8px 10px; margin-bottom:var(--spacing-sm);
  border:1px solid var(--color-border); border-radius:var(--radius-sm);
  background:var(--color-bg); color:var(--color-text); font-size:0.8rem;
  font-family:inherit; box-sizing:border-box; }
.login__input:focus { outline:none; border-color:var(--color-accent); }
.login__error { margin-top:var(--spacing-md); font-size:0.74rem; color:var(--color-danger); }
</style>
