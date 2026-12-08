#!/bin/sh
# 패키지 관리자(apt)와 **그것만 쓰던 꾸러미**를 이미지에서 걷어낸다(2026-12-08 · 포스코 이미지 취약점).
#
# 왜: 컨테이너는 실행 중에 꾸러미를 깔지 않는다 — 고침은 새 이미지로만 들어온다. 그런데 apt 가
#     끌고 온 gnutls · nettle · p11-kit 등이 우분투 이미지마다 중간 8~9건으로 남았다(고친 판 없음).
#     12-08 에 이 PC 에서 시험 이미지로 재고(372 → 281) 분리 예행 · 생성 한 건까지 확인했다.
#
# 함께 빠지는 것(gnutls 에 기대는 것): git(libcurl3-gnutls) · curl(libcurl4) · libldap2 · gnupg · dirmngr ·
#     p11-kit. 포스코 판은 git(Proposals sandbox — 화면을 끈다) · curl(parser · gateway healthcheck →
#     bash /dev/tcp 로 바꿈)을 쓰지 않는다.
#
# **지우기 전에 시뮬레이션한다.** 지울 목록에 ALLOW 밖의 꾸러미가 하나라도 있으면 지우지 않고 멈춘다 —
#     기반판이 바뀌어 앱이 쓰는 꾸러미가 딸려 나가는 일을 굽기에서 막는다.
set -eu
. /etc/os-release

case "$ID" in
  ubuntu) CHAIN="apt libapt-pkg6.0t64 gpgv ubuntu-keyring" ;;
  debian) CHAIN="apt libapt-pkg7.0 sqv debian-archive-keyring" ;;
  *) echo "drop-apt: 모르는 배포판 '$ID' — 그대로 둔다" >&2; exit 0 ;;
esac
CHAIN="$CHAIN libgnutls30t64 libp11-kit0 libtasn1-6 libhogweed6t64 libnettle8t64"
ALLOW="$CHAIN gpgv git libcurl3t64-gnutls libcurl4t64 curl libldap2 librtmp1 gnupg dirmngr p11-kit p11-kit-modules"

# 깔려 있는 것만 넘긴다(없는 이름을 주면 apt 가 멈춘다)
present=""
for p in $CHAIN; do
  if dpkg-query -W -f '${Status}' "$p" 2>/dev/null | grep -q 'install ok installed'; then present="$present $p"; fi
done
[ -n "$present" ] || { echo "drop-apt: 걷을 것이 없다"; exit 0; }

will=$(apt-get -s purge --allow-remove-essential -y $present 2>/dev/null | awk '/^Purg /{print $2}')
bad=""
for p in $will; do
  case " $ALLOW " in *" $p "*) ;; *) bad="$bad $p" ;; esac
done
if [ -n "$bad" ]; then
  echo "drop-apt: 허용 밖의 꾸러미가 함께 지워진다 —$bad — 멈춘다" >&2
  exit 1
fi
# 딸려 온 꾸러미(apt 가 "자동 설치 · 이제 아무도 안 씀"으로 아는 것 — git 의 perl · krb5 등)도 같이 걷는다.
# apt 를 지운 뒤에는 autoremove 를 못 하므로 한 번에 한다. 남는 꾸러미가 기대는 것은 apt 가 지우지 않는다.
auto=$(apt-get -s purge --auto-remove --allow-remove-essential -y $present 2>/dev/null | awk '/^Purg /{print $2}')
echo "drop-apt: 지운다 —" $will
echo "drop-apt: 딸려 지운다 —" $(for p in $auto; do case " $(echo $will) " in *" $p "*) ;; *) printf '%s ' "$p" ;; esac; done)
DEBIAN_FRONTEND=noninteractive apt-get purge -y -qq --auto-remove --allow-remove-essential $present >/dev/null
rm -rf /var/lib/apt /var/cache/apt /etc/apt/sources.list.d/* 2>/dev/null || true
