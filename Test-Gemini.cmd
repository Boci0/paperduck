@echo off
setlocal
title Paperduck - Gemini Live check
echo Paperduck will test Gemini Live and Hydrogen using synthetic speech.
echo This uses your saved Gemini key and may incur API charges.
echo No microphone, screen or chat history is used.
if not exist "%~dp0.venv\Scripts\python.exe" (
    echo Missing project environment. Keep this file in the Paperduck project folder.
    pause
    exit /b 1
)
"%~dp0.venv\Scripts\python.exe" -u "%~dp0scripts\interview_smoke.py" --live
set "result=%errorlevel%"
echo.
if "%result%"=="0" (echo PASS - Gemini Live and Hydrogen both responded.) else (echo Check failed. See the last message above.)
pause
exit /b %result%
