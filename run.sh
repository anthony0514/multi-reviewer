#!/usr/bin/env bash
# 라벨링 서버 실행:  ./run.sh <이미지 상위 폴더> [추가 옵션]
#   예) ./run.sh /data          (/data/20261122, /data/20261123 ... 날짜 폴더들이 들어 있는 폴더)
#       접속하면 이름 + 비밀번호 -> 작업할 날짜 폴더를 고릅니다
#   날짜 폴더 하나만 줘도 됩니다:  ./run.sh /data/20261122
#   결과는 <날짜 폴더>/<날짜>_불량 에 저장됩니다 (다른 곳: --out-base /경로 -> /경로/<날짜>)
#   환경 변수: PORT (기본 8765), HOST (기본 0.0.0.0), PYTHON (기본 .venv/bin/python, 없으면 python3)
set -e
cd "$(dirname "$0")"
DATA="${1:-}"
if [ -z "$DATA" ]; then
  echo "사용법: $0 <이미지 상위 폴더 | 날짜 폴더> [추가 옵션]"; exit 1
fi
shift
if [ ! -d "$DATA/subcam" ] && ! ls -d "$DATA"/*/subcam >/dev/null 2>&1; then
  echo "오류: $DATA 안에 subcam 이 있는 날짜 폴더가 없습니다"; exit 1
fi
if [ -z "${C1_REVIEW_KEY:-}" ] && [ ! -s "$HOME/.c1_review/password.txt" ]; then
  echo "오류: 접속 비밀번호가 없습니다. 먼저 한 번 설정하세요:"
  echo "  mkdir -p ~/.c1_review && printf '%s' '비밀번호' > ~/.c1_review/password.txt && chmod 600 ~/.c1_review/password.txt"
  exit 1
fi
if [ -z "${PYTHON:-}" ]; then
  if [ -x .venv/bin/python ]; then PYTHON=.venv/bin/python; else PYTHON=python3; fi
fi
exec "$PYTHON" src/c1_review.py "$DATA" --no-browser \
  --host "${HOST:-0.0.0.0}" --port "${PORT:-8765}" "$@"
