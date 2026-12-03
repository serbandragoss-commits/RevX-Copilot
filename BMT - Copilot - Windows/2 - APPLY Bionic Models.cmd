@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Model_Tuner_Last_Apply.txt"
set /p "CONFIRM=Press ENTER to unload verified local cached models and APPLY settings; type anything to cancel: "
if defined CONFIRM (echo Apply cancelled. No settings changed.& pause& exit /b 0)
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%bionic_model_tuner_windows_verified.py" --profile windows --apply --confirm APPLY %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Apply failed with exit code %RESULT%.
pause
exit /b %RESULT%
