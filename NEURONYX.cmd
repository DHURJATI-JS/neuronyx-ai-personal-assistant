@echo off
rem NEURONYX // tty - one-click installer + runner. Double-click me.
rem   NEURONYX.cmd               install anything missing, start the services and the app, open the browser
rem   NEURONYX.cmd -Background   same, but keep the app running hidden (stop it with Stop-NEURONYX.cmd)
title NEURONYX // tty
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\nyx.ps1" start %*
if errorlevel 1 (
  echo.
  echo NEURONYX could not start - read the message above.
  pause
)
