@echo off
chcp 65001 >nul
rem 처음 한 번: 가상환경(.venv) + 패키지 설치 + 접속 비밀번호 설정
rem   init.bat               비밀번호 파일이 없을 때만 물어봄
rem   init.bat /password     비밀번호 다시 정하기
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PY="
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
%PY% -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)"
if errorlevel 1 (
  echo  Python 3.9 이상이 필요합니다.
  %PY% --version
  pause
  exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
  echo  가상환경 만드는 중: .venv
  %PY% -m venv .venv
  if errorlevel 1 goto fail
)
echo  패키지 설치 중 - 인터넷 연결이 필요합니다
".venv\Scripts\python.exe" -m pip install -q --upgrade pip
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
if errorlevel 1 goto fail
echo  패키지 설치 완료

set "PWFILE=%USERPROFILE%\.c1_review\password.txt"
if /i "%~1"=="/password" goto setpw
if exist "%PWFILE%" goto done
:setpw
echo.
echo  접속 비밀번호를 정합니다. 작업자들이 브라우저에서 입력할 비밀번호입니다.
".venv\Scripts\python.exe" -c "import getpass,pathlib,sys; p=pathlib.Path.home()/'.c1_review'; p.mkdir(exist_ok=True); a=getpass.getpass(' 비밀번호: ').strip(); b=getpass.getpass(' 한 번 더: ').strip(); sys.exit(2 if not a or a!=b else (p/'password.txt').write_text(a,encoding='utf-8') and 0)"
if errorlevel 1 (
  echo  비밀번호가 비었거나 서로 다릅니다. .\init.bat /password 로 다시 하세요.
  pause
  exit /b 1
)
echo  저장했습니다: %PWFILE%

:done
echo.
echo  준비 끝. images 폴더에 사진 폴더를 넣고 실행:  .\run.bat
pause
exit /b 0

:fail
echo.
echo  설치에 실패했습니다. 위 메시지를 확인하세요.
pause
exit /b 1
