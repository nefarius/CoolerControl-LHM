@echo off
rem SPDX-License-Identifier: GPL-3.0-or-later
rem Put this script in the shared notice directory and run it inside the VM.
setlocal
set "notice=%~dp0shutdown.notice"
echo shutdown>"%notice%" || exit /b 1

"%SystemRoot%\System32\shutdown.exe" /s /t 0
if errorlevel 1 (
    del /q "%notice%"
    exit /b 1
)
