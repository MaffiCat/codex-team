@echo off
setlocal
where py.exe >nul 2>nul
if errorlevel 1 (
  python -I -B "%~dp0team.py" %*
) else (
  py -3 -I -B "%~dp0team.py" %*
)
if errorlevel 1 (
  echo Codex Team: command failed.
  if "%~1"=="" pause
  exit /b 1
)
