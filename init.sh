#!/usr/bin/env bash
# 처음 한 번: 가상환경(.venv) 만들고 패키지 설치, 비밀번호 파일 확인
#   ./init.sh            (PYTHON=python3.11 ./init.sh 로 파이썬 지정 가능)
set -e
cd "$(dirname "$0")"
PY="${PYTHON:-python3}"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
  echo "오류: Python 3.9 이상이 필요합니다 ($PY: $("$PY" --version 2>&1))"; exit 1
fi
if [ ! -x .venv/bin/python ]; then
  echo "가상환경 만드는 중: .venv ($("$PY" --version))"
  "$PY" -m venv .venv
fi
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -r requirements.txt
echo "패키지 설치 완료"
if [ -z "${C1_REVIEW_KEY:-}" ] && [ ! -s "$HOME/.c1_review/password.txt" ]; then
  echo
  echo "접속 비밀번호가 아직 없습니다. 한 번 설정하세요:"
  echo "  mkdir -p ~/.c1_review && printf '%s' '비밀번호' > ~/.c1_review/password.txt && chmod 600 ~/.c1_review/password.txt"
fi
echo
echo "실행: ./run.sh /경로/이미지폴더"
