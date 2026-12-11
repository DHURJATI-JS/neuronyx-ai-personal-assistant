@echo off
rem Stops the NEURONYX app and its docker services. Your data (database, files, models) is kept.
title Stop NEURONYX
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\nyx.ps1" stop
timeout /t 4 >nul
