@echo off
chcp 65001 >nul
rem 원클릭: 아래 두 폴더의 이음부 균열(joint_crack) 박스를 모두 도로 연결부(road_joint, 11번)로 바꿉니다.
rem   예전 버전이 기타 균열(other_crack)로 바꿔 둔 박스도 도로 연결부로 옮깁니다 (사람이 그린 기타 균열은 그대로).
rem   images\GT_main_c2_261120_김가은+장병근
rem   images\GT_main_261120_c2_장지성
rem 다시 실행해도 괜찮습니다 (바꿀 것이 없으면 0개). 바꾸기 전 내용은 logs\...\edits.jsonl 에 남습니다.
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY="%~dp0.venv\Scripts\python.exe""
if not defined PY (py -3 -c "import sys" >nul 2>nul && set "PY=py -3")
if not defined PY (python -c "import sys" >nul 2>nul && set "PY=python")
if not defined PY (python3 -c "import sys" >nul 2>nul && set "PY=python3")
if not defined PY (
  echo  Python 3 를 찾지 못했습니다. 먼저 .\init.bat 을 실행하세요.
  pause
  exit /b 1
)
%PY% src\fix_261120.py
echo.
pause
