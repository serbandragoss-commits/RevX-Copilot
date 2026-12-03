@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Claw8_Last_Apply.txt"
set /p "CONFIRM=Type APPLY to write defaults for verified local GGUF models only: "
if /i not "%CONFIRM%"=="APPLY" (echo Apply cancelled. No settings changed.& pause& exit /b 0)
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%..\BMT - Copilot - Windows\bionic_model_tuner_windows_localfix.py" --profile claw8 --apply --confirm APPLY %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Apply failed with exit code %RESULT%.
pause
exit /b %RESULT%
