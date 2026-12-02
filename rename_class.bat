@echo off
chcp 65001 >nul
rem 클래스 일괄 변경:  .\rename_class.bat [폴더] [바꿀 클래스] [새 클래스]
rem   예) .\rename_class.bat images\GT_main_c1 joint_crack other_crack
rem       .\rename_class.bat images\GT_main_c1\090023_078_c1 6 7      (화면 번호도 됨)
rem   먼저 몇 개가 바뀌는지 보여주고, Y 를 입력해야 실제로 바꿉니다.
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
set "DIR=%~1"
set "FROM=%~2"
set "TO=%~3"
if not defined DIR set /p "DIR=폴더 (예: images\GT_main_c1 또는 images\GT_main_c1\090023_078_c1): "
if not defined FROM set /p "FROM=바꿀 클래스 (이름 또는 화면 번호, 예: joint_crack 또는 6): "
if not defined TO set /p "TO=새 클래스 (이름 또는 화면 번호, 예: other_crack 또는 7): "
echo.
%PY% src\rename_class.py "%DIR%" "%FROM%" "%TO%" --dry
if errorlevel 1 (
  pause
  exit /b 1
)
echo.
set "OK="
set /p "OK=위 내용대로 바꿀까요? (Y 입력 후 Enter): "
if /i not "%OK%"=="Y" (
  echo  취소했습니다. 아무것도 바꾸지 않았습니다.
  pause
  exit /b 0
)
%PY% src\rename_class.py "%DIR%" "%FROM%" "%TO%"
echo.
pause
