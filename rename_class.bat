@echo off
rem Change one class into another in a folder:  .\rename_class.bat [folder] [from] [to]
rem   e.g. .\rename_class.bat images\GT_main_c1 joint_crack other_crack
rem        .\rename_class.bat images\GT_main_c1\090023_078_c1 6 7   (screen numbers work too)
rem Shows the count first, changes only after you type Y.
rem Keep this file ASCII only: cmd cuts lines with Korean text in the wrong place.
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PY="
if exist "%~dp0.venv\Scripts\python.exe" set "PY="%~dp0.venv\Scripts\python.exe""
if not defined PY (py -3 -c "import sys" >nul 2>nul && set "PY=py -3")
if not defined PY (python -c "import sys" >nul 2>nul && set "PY=python")
if not defined PY (python3 -c "import sys" >nul 2>nul && set "PY=python3")
if not defined PY (
  echo  Python 3 not found. Run .\init.bat first.
  pause
  exit /b 1
)
set "DIR=%~1"
set "FROM=%~2"
set "TO=%~3"
if not defined DIR set /p "DIR=Folder (e.g. images\GT_main_c1): "
if not defined FROM set /p "FROM=From class (name or screen number, e.g. joint_crack or 6): "
if not defined TO set /p "TO=To class (name or screen number, e.g. other_crack or 7): "
echo.
%PY% src\rename_class.py "%DIR%" "%FROM%" "%TO%" --dry
if errorlevel 1 (
  pause
  exit /b 1
)
echo.
set "OK="
set /p "OK=Change them? Type Y and Enter: "
if /i not "%OK%"=="Y" (
  echo  Canceled. Nothing changed.
  pause
  exit /b 0
)
%PY% src\rename_class.py "%DIR%" "%FROM%" "%TO%"
echo.
pause
