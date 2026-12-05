@echo off
title OpenRaven - Polymega GC01 light gun
:: Play OpenRaven with the Polymega GC01 light gun. See README.md in this folder.
::   1. checks that the gun is found
::   2. calibration: sweep the gun, then shoot the nine targets
::   3. starts the light gun helper, which starts OpenRaven (start_windows.bat)
:: The white frame shows while the game is the window in front. The helper stops by itself
:: when the game closes. Ctrl+Alt+Q stops it at any time.
::
::   play_with_gc01.bat          calibrate, then play
::   play_with_gc01.bat nocal    reuse the last calibration
::   play_with_gc01.bat debug    also save camera pictures and a log in captures\ (they show your room)
setlocal
cd /d "%~dp0"
for %%I in ("%~dp0..\..") do set "GAME_ROOT=%%~fI"
set "PY=%~dp0.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [GC01] The helper is not set up yet. Double-click setup_gc01.bat first.
    goto fail
)
if not exist "%GAME_ROOT%\start_windows.bat" (
    echo [GC01] start_windows.bat was not found in "%GAME_ROOT%".
    echo [GC01] This folder belongs in OpenRaven\lightgun\polymega-gc01.
    goto fail
)

set "CAL=--calibrate"
set "SAVE="
:args
if "%~1"=="" goto run
if /i "%~1"=="nocal" set "CAL=--calibrate-if-needed"
if /i "%~1"=="debug" set "SAVE=1"
shift
goto args

:run
"%PY%" gundriver.py --profile profiles\openraven.json --check
if errorlevel 1 (
    echo.
    echo [GC01] The gun was not found. Plug it in, close other programs that use its camera, and try again.
    goto fail
)
echo.
if defined SAVE goto run_debug
"%PY%" -u gundriver.py --profile profiles\openraven.json %CAL% --run "%GAME_ROOT%\start_windows.bat"
if errorlevel 1 goto fail
goto done

:run_debug
for /f %%t in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "TS=%%t"
"%PY%" -u gundriver.py --profile profiles\openraven.json %CAL% --save-frames "captures\session_%TS%" --run "%GAME_ROOT%\start_windows.bat"
if errorlevel 1 goto fail
echo.
echo [GC01] Session files are in captures\session_%TS%

:done
echo.
echo [GC01] Finished.
"%SystemRoot%\System32\timeout.exe" /t 5 >nul
exit /b 0

:fail
echo.
echo [GC01] Stopped. Press any key to close...
pause >nul
exit /b 1
