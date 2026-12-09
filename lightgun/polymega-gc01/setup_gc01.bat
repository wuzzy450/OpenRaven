@echo off
title OpenRaven - Polymega GC01 light gun set-up
:: One-time set-up for the Polymega GC01 light gun helper. See README.md in this folder.
:: Makes a private Python environment here (.venv), installs NumPy and OpenCV into it,
:: runs the self-test and checks that the gun is found. Safe to run again.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_gc01.ps1" %*
echo.
echo Press any key to close...
pause >nul
