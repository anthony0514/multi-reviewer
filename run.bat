@echo off
chcp 65001 >nul
rem 라벨링 서버 실행:  .\run.bat [추가 옵션]
rem   이 폴더의 images\ 와 logs\ 를 엽니다 (images\<상위폴더>\<하위폴더>\사진).
rem   포트 / 주소 바꾸기: PowerShell 은 $env:PORT=9000 , cmd 는 set PORT=9000 한 뒤 실행 (기본 8765, 0.0.0.0)
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not defined PORT set "PORT=8765"
if not defined HOST set "HOST=0.0.0.0"
if not defined C1_REVIEW_KEY if not exist "%USERPROFILE%\.c1_review\password.txt" (
  echo  오류: 접속 비밀번호가 없습니다. 먼저 .\init.bat 을 실행하세요.
  pause
  exit /b 1
)
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY="%~dp0.venv\Scripts\python.exe""
if not defined PY (py -3 -c "import sys" >nul 2>nul && set "PY=py -3")
if not defined PY (python -c "import sys" >nul 2>nul && set "PY=python")
if not defined PY (python3 -c "import sys" >nul 2>nul && set "PY=python3")
if not defined PY (
  echo.
  echo  Python 3 를 찾지 못했습니다.
  echo  https://www.python.org/downloads/ 에서 설치한 뒤 다시 실행하세요.
  echo  설치할 때 "Add python.exe to PATH" 를 꼭 체크하세요.
  echo.
  pause
  exit /b 1
)
echo  사용 Python: %PY%
echo  라벨링 서버를 시작합니다. 이 창을 닫으면 서버가 꺼집니다.
echo  GitHub 에 새 코드가 올라오면 5분 안에 받아서 서버가 스스로 다시 시작합니다.
echo.
rem 아래 블록은 cmd 가 한 번에 읽어 둡니다: 실행 중 git pull 로 이 파일이 바뀌어도 안전
(
  %PY% src\reviewer.py --host %HOST% --port %PORT% %*
  echo.
  echo  서버가 종료되었습니다. 위에 오류가 있으면 캡처해 두세요.
  pause
  exit /b
)
