@echo off
rem One click: in the two 261120 c2 folders, move other_crack (7) and joint_crack (6) boxes to road_joint (11).
rem The folder names are in src\fix_261120.py. Safe to run again (0 the second time).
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
%PY% src\fix_261120.py
echo.
pause
