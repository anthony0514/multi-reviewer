@echo off
chcp 65001 >nul
rem 라벨링 서버 실행:  run.bat <이미지 상위 폴더> [추가 옵션]
rem   예) run.bat D:\images          (D:\images\20261122, D:\images\20261123 ... 날짜 폴더들)
rem       접속하면 이름 + 비밀번호 -> 작업할 날짜 폴더를 고릅니다
rem   날짜 폴더 하나만 줘도 됩니다:  run.bat D:\images\20261122
rem   결과는 <날짜 폴더>\<날짜>_불량 에 저장 (다른 곳: --out-base E:\결과 -> E:\결과\<날짜>)
rem   포트 / 주소 바꾸기: set PORT=9000 그리고 set HOST=127.0.0.1 한 뒤 run.bat  (기본 8765, 0.0.0.0)
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not defined PORT set "PORT=8765"
if not defined HOST set "HOST=0.0.0.0"
if "%~1"=="" (
  echo  사용법: .\run.bat 이미지상위폴더 [추가 옵션]
  echo  예:     .\run.bat D:\images
  pause
  exit /b 1
)
set "DATA=%~1"
set "FOUND="
if exist "%DATA%\subcam\" set "FOUND=1"
if not defined FOUND for /d %%D in ("%DATA%\*") do if exist "%%~D\subcam\" set "FOUND=1"
if not defined FOUND (
  echo  오류: %DATA% 안에 subcam 이 있는 날짜 폴더가 없습니다.
  pause
  exit /b 1
)
if not defined C1_REVIEW_KEY if not exist "%USERPROFILE%\.c1_review\password.txt" (
  echo  오류: 접속 비밀번호가 없습니다. 먼저 init.bat 을 실행하세요.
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
echo  다른 PC 에서 접속: http://이PC의IP:%PORT%/
echo.
%PY% src\c1_review.py --no-browser --host %HOST% --port %PORT% %*
echo.
echo  서버가 종료되었습니다. 위에 오류가 있으면 캡처해 두세요.
pause
